"""Live ClickHouse: the end-user and session label reads need no dictionary.

``resolve_user_ids``, ``resolve_end_user_fields``, ``resolve_external_session_ids``
and the public metrics ``end_user`` group read ``end_users`` / ``trace_sessions``
directly. This module applies the repo's v2 schema to its own database, drops
``end_users_dict`` and ``trace_sessions_dict``, stops merges so every version
stays in its own part, and checks the reads: latest version wins, a tombstone
hides the row, a remapped id resolves to its curated row, a missing id is
``None``, and the project scope never returns another project's row.
"""

from __future__ import annotations

import os
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import urlparse

import pytest

from conftest import (
    _ch_test_apply_v2_schema,
    _ch_test_native_client,
    _ch_test_owned_database,
    _open_ch_test_http_client,
)
from tracer.services.clickhouse.v2 import end_user_dict_reader as eu_reader
from tracer.services.clickhouse.v2 import trace_session_dict_reader as ts_reader
from tracer.services.public_query.builder import PublicObserveQueryBuilder
from tracer.services.public_query.fields import TRACES
from tracer.services.public_query.translator import compile_public_comparisons

pytestmark = pytest.mark.integration

P1 = uuid.uuid4()
P2 = uuid.uuid4()
ORG = uuid.uuid4()
T0 = datetime(2026, 8, 1, 12, tzinfo=UTC)

EU = {name: uuid.uuid4() for name in ("A", "B", "C", "D", "E", "F_OLD", "F_NEW")}
EU_UNCURATED = uuid.uuid4()
TS = {name: uuid.uuid4() for name in ("S1", "S2", "S3", "S4", "S5", "S6_OLD", "S6_NEW")}
MISSING = str(uuid.uuid4())
DICTIONARIES = ("end_users_dict", "trace_sessions_dict")


def _end_user(
    project, eid, user_id, *, version, user_type=None, user_hash="", deleted=0
):
    return (project, eid, ORG, user_id, user_type, user_hash, T0, T0 + version, deleted)


def _session(project, sid, external, *, version, deleted=0):
    return (project, sid, external, T0, T0 + version, deleted)


@pytest.fixture(scope="module")
def owned_db():
    pytest.importorskip("clickhouse_connect")
    with _ch_test_owned_database("test_dimension_direct_reads_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as client:
            for name in DICTIONARIES:
                client.execute(f"DROP DICTIONARY {name}")
            for table in ("end_users", "trace_sessions", "spans"):
                client.execute(f"SYSTEM STOP MERGES {table}")
            one = timedelta(seconds=1)
            two = timedelta(seconds=2)
            eu_insert = (
                "INSERT INTO end_users (project_id, end_user_id, organization_id, "
                "user_id, user_id_type, user_id_hash, first_seen, version, "
                "is_deleted) VALUES"
            )
            # Each INSERT is its own part, so FINAL has to pick the version.
            client.execute(
                eu_insert,
                [
                    _end_user(
                        P1,
                        EU["A"],
                        "alice",
                        version=one,
                        user_type="email",
                        user_hash="h-a",
                    ),
                    _end_user(P1, EU["B"], "bob", version=one),
                    _end_user(P1, EU["C"], "carol-old", version=one),
                    _end_user(P2, EU["D"], "dave", version=one),
                    _end_user(P1, EU["E"], "", version=one, user_type=""),
                    _end_user(P1, EU["F_OLD"], "frank", version=one),
                ],
            )
            client.execute(
                eu_insert,
                [
                    _end_user(P1, EU["B"], "bob", version=two, deleted=1),
                    _end_user(P1, EU["C"], "carol", version=two),
                ],
            )
            client.execute(
                "INSERT INTO end_user_id_remap (old_id, new_id) VALUES",
                [(EU["F_OLD"], EU["F_NEW"])],
            )
            ts_insert = (
                "INSERT INTO trace_sessions (project_id, trace_session_id, "
                "external_session_id, first_seen, version, is_deleted) VALUES"
            )
            client.execute(
                ts_insert,
                [
                    _session(P1, TS["S1"], "ext-1", version=one),
                    _session(P1, TS["S2"], "ext-2", version=one),
                    _session(P1, TS["S3"], "", version=one),
                    _session(P2, TS["S4"], "ext-4", version=one),
                    _session(P1, TS["S5"], "old-name", version=one),
                    _session(P1, TS["S6_OLD"], "ext-6", version=one),
                ],
            )
            client.execute(
                "INSERT INTO trace_session_id_remap (old_id, new_id) VALUES",
                [(TS["S6_OLD"], TS["S6_NEW"])],
            )
            client.execute(
                ts_insert,
                [
                    _session(P1, TS["S2"], "ext-2", version=two, deleted=1),
                    _session(P1, TS["S5"], "new-name", version=two),
                ],
            )
            left = client.execute(
                "SELECT count() FROM system.dictionaries WHERE database = "
                "currentDatabase() AND name IN %(names)s",
                {"names": DICTIONARIES},
            )
            assert left == [(0,)]
            client.database_name = database
            yield client


@pytest.fixture
def readers(monkeypatch, owned_db):
    """Point both readers' cached clients at the owned database."""

    database = owned_db.database_name
    probe = _open_ch_test_http_client(database=database, connect_timeout=5)
    try:
        target = urlparse(probe.url)
    finally:
        probe.close()
    config = {
        "host": target.hostname,
        "http_port": target.port,
        "tcp_port": 0,
        "user": os.getenv("CH25_USER") or "default",
        "password": os.getenv("CH25_PASSWORD") or "",
        "database": database,
        "server_enforced_readonly": False,
    }
    for reader in (eu_reader, ts_reader):
        reader._reset_client()
        monkeypatch.setattr(reader, "get_v2_config", lambda: config)
    yield
    for reader in (eu_reader, ts_reader):
        reader._reset_client()


def _ids(*names):
    return [str(EU[name]) for name in names]


def test_resolve_user_ids_reads_latest_live_rows(readers):
    got = eu_reader.resolve_user_ids(_ids("A", "B", "C", "D", "E", "F_NEW") + [MISSING])

    assert got == {
        str(EU["A"]): "alice",
        str(EU["B"]): None,  # latest version is a tombstone
        str(EU["C"]): "carol",  # latest version wins
        str(EU["D"]): "dave",
        str(EU["E"]): "",  # present row, empty label
        str(EU["F_NEW"]): "frank",  # new id resolves through the remap
        MISSING: None,
    }


def test_resolve_user_ids_project_scope_never_returns_another_project(readers):
    got = eu_reader.resolve_user_ids(_ids("A", "D"), project_ids=[str(P1)])

    assert got == {str(EU["A"]): "alice", str(EU["D"]): None}


def test_resolve_end_user_fields_keeps_fk_semantics(readers):
    missing = {"user_id": None, "user_id_type": None, "user_id_hash": None}

    got = eu_reader.resolve_end_user_fields(
        _ids("A", "B", "D", "E", "F_NEW") + [MISSING], project_ids=[str(P1)]
    )

    assert got == {
        str(EU["A"]): {
            "user_id": "alice",
            "user_id_type": "email",
            "user_id_hash": "h-a",
        },
        str(EU["B"]): missing,
        str(EU["D"]): missing,  # another project's row is not used
        # '' label and hash read as None; the Nullable type stays ''.
        str(EU["E"]): {"user_id": None, "user_id_type": "", "user_id_hash": None},
        str(EU["F_NEW"]): {
            "user_id": "frank",
            "user_id_type": None,
            "user_id_hash": None,
        },
        MISSING: missing,
    }


def test_resolve_external_session_ids_reads_latest_live_rows(readers):
    ids = [str(TS[name]) for name in ("S1", "S2", "S3", "S4", "S5")] + [MISSING]

    unscoped = ts_reader.resolve_external_session_ids(ids)
    scoped = ts_reader.resolve_external_session_ids(ids, project_ids=[str(P1)])

    expected = {
        str(TS["S1"]): "ext-1",
        str(TS["S2"]): None,  # tombstoned
        str(TS["S3"]): None,  # '' reads as None
        str(TS["S4"]): "ext-4",
        str(TS["S5"]): "new-name",
        MISSING: None,
    }
    assert unscoped == expected
    assert scoped == {**expected, str(TS["S4"]): None}


def test_session_exists_reads_the_latest_row_of_one_project(readers):
    exists = ts_reader.session_exists

    assert exists(P1, TS["S1"]) is True
    assert exists(P1, TS["S2"]) is False  # latest version is a tombstone
    assert exists(P1, TS["S4"]) is False  # another project's session
    assert exists(P2, TS["S4"]) is True
    assert exists(P1, TS["S6_OLD"]) is True
    assert exists(P1, TS["S6_NEW"]) is True  # resolves through the remap
    assert exists(P1, MISSING) is False


@pytest.mark.django_db
def test_resolve_session_fields_reads_latest_live_rows(readers, monkeypatch):
    ids = [str(session_id) for session_id in TS.values()] + [MISSING]

    def read(**scope):
        fields = ts_reader.resolve_session_fields(ids, **scope)
        return {
            session_id: (record["external_session_id"], record["project_id"])
            for session_id, record in fields.items()
        }

    in_p1 = {
        str(TS["S1"]): ("ext-1", str(P1)),
        str(TS["S3"]): (None, str(P1)),  # '' reads as None
        str(TS["S5"]): ("new-name", str(P1)),
        str(TS["S6_OLD"]): ("ext-6", str(P1)),
        str(TS["S6_NEW"]): ("ext-6", str(P1)),  # resolves through the remap
    }
    # The tombstoned S2 and the unknown id are absent.
    assert read() == {**in_p1, str(TS["S4"]): ("ext-4", str(P2))}
    assert read(project_id=str(P1)) == in_p1
    assert read(project_ids=[str(P1)]) == in_p1
    # A scope too large to bind resolves the same sessions.
    monkeypatch.setattr(ts_reader, "_MAX_BOUND_PROJECT_IDS", 0)
    assert read(project_ids=[str(P1)]) == in_p1


def _root(minute, end_user_id):
    start = T0 + timedelta(minutes=minute)
    return {
        "project_id": P1,
        "observation_type": "llm",
        "start_time": start,
        "trace_id": str(uuid.uuid4()),
        "id": f"root-{minute}",
        "parent_span_id": "",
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


def test_public_metrics_end_user_group_reads_project_users(owned_db):
    rows = [
        _root(1, EU["A"]),
        _root(2, EU["A"]),
        _root(3, EU["C"]),
        _root(4, EU_UNCURATED),
        _root(5, EU["D"]),  # a P2 user on a P1 span keeps its id
        _root(6, EU["E"]),  # empty curated label: the null group
        _root(7, None),
        _root(8, uuid.UUID(int=0)),
    ]
    owned_db.execute(f"INSERT INTO spans ({', '.join(rows[0])}) VALUES", rows)

    start, end = T0, T0 + timedelta(hours=1)
    items = compile_public_comparisons(TRACES, [], start_time=start, end_time=end)
    builder = PublicObserveQueryBuilder(project_id=str(P1), filters=items)
    query, params = builder.build_public_metrics(
        start=start,
        end=end,
        interval="none",
        group="end_user",
        group_key=None,
        metrics=["span_count"],
        groups_limit=20,
    )
    assert "dictGet" not in query

    result, columns = owned_db.execute(query, params, with_column_types=True)
    names = [name for name, _type in columns]
    counts = {
        row["grp"]: row["span_count"]
        for row in (dict(zip(names, r, strict=True)) for r in result)
    }

    assert counts == {
        "alice": 2,
        "carol": 1,
        str(EU_UNCURATED): 1,
        str(EU["D"]): 1,
        "": 3,
    }
