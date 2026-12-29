"""A later span without ``user.id.hash`` / ``user.metadata`` keeps the stored ones.

``end_users`` is a whole-row ReplacingMergeTree(version), so the live writer
versions a row that carries neither field at the Unix epoch: it creates the user
but never replaces a stored row. Within one batch, a later span's hash or
metadata replaces the earlier one only when it carries it.

The live half writes the writer's own rows into an owned test database, forces
the merge with ``OPTIMIZE ... FINAL`` and reads through the production reader.
"""

from __future__ import annotations

import json
import os
import uuid
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from tracer.services.clickhouse.v2 import end_user_dict_reader as eu_reader
from tracer.services.clickhouse.v2.curated_writer import (
    _END_USER_COLUMNS,
    CuratedEndUser,
    _curated_end_user_to_row,
    end_user_carries_hash,
    end_user_carries_metadata,
)
from tracer.utils.trace_ingestion import _resolve_end_user_ids

PROJECT = uuid.uuid4()
ORG = uuid.uuid4()
PRO = {"plan": "pro"}
VERSION = _END_USER_COLUMNS.index("version")
EPOCH_YEAR = 1970


def _eu(end_user_id, *, user_id_hash=None, metadata=None) -> CuratedEndUser:
    return CuratedEndUser(
        project_id=PROJECT,
        end_user_id=end_user_id,
        organization_id=ORG,
        user_id=f"user-{end_user_id}",
        user_id_hash=user_id_hash,
        metadata=metadata,
    )


# ── Writer: version of a row without hash and metadata ─────────────────────
@pytest.mark.parametrize(
    ("user_id_hash", "metadata", "epoch"),
    [
        (None, {}, True),  # otel.py default for an identity-only span
        ("", None, True),
        ("H1", {}, False),
        (None, PRO, False),
        ("H1", PRO, False),
    ],
)
def test_row_without_hash_and_metadata_is_versioned_at_epoch(
    user_id_hash, metadata, epoch
):
    row = _curated_end_user_to_row(
        _eu(uuid.uuid4(), user_id_hash=user_id_hash, metadata=metadata)
    )

    assert (row[VERSION].year == EPOCH_YEAR) is epoch


# Shared with the Go writer (fi-collector/pkg/curatedwriter/curatedwriter_test.go);
# relative to the repository root, three levels above futureagi/tracer/tests/.
SHARED_CASES = (
    Path(__file__).resolve().parents[3]
    / "fi-collector/pkg/curatedwriter/testdata/end_user_carries.json"
)


def _shared_cases() -> list[dict]:
    return json.loads(SHARED_CASES.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", _shared_cases(), ids=lambda case: case["name"])
def test_shared_end_user_carries_cases(case):
    row = _curated_end_user_to_row(
        _eu(
            uuid.uuid4(),
            user_id_hash=case["user_id_hash"],
            metadata=case["metadata"],
        )
    )

    assert end_user_carries_hash(case["user_id_hash"]) is case["carries_hash"]
    assert end_user_carries_metadata(case["metadata"]) is case["carries_metadata"]
    assert (row[VERSION].year == EPOCH_YEAR) is (case["version"] == "epoch")


# ── Batch: one row per user, last carried value per field ──────────────────
def _span(user_id_hash=None, metadata=None) -> dict:
    project = SimpleNamespace(id=PROJECT)
    end_user = {"user_id": "u1", "project": project, "user_id_type": None}
    if user_id_hash is not None:
        end_user["user_id_hash"] = user_id_hash
    end_user["metadata"] = metadata if metadata is not None else {}
    return {"end_user": end_user}


@pytest.mark.parametrize(
    ("spans", "want_hash", "want_metadata"),
    [
        ([_span("H1", PRO), _span()], "H1", PRO),
        ([_span(), _span("H1", PRO)], "H1", PRO),
        ([_span("H1", PRO), _span(), _span("H2")], "H2", PRO),
        (
            [_span("H1", PRO), _span(metadata={"plan": "free"})],
            "H1",
            {"plan": "free"},
        ),
    ],
)
def test_batch_keeps_last_carried_hash_and_metadata(spans, want_hash, want_metadata):
    _, curated = _resolve_end_user_ids(spans, str(ORG))

    assert len(curated) == 1
    assert curated[0].user_id_hash == want_hash
    assert curated[0].metadata == want_metadata


# ── Live ClickHouse: the stored values survive a merge ─────────────────────
FULL = uuid.uuid4()  # full row, then identity-only
BARE_FIRST = uuid.uuid4()  # identity-only, then full
ONLY_BARE = uuid.uuid4()  # identity-only rows only: the user still exists
HASH_LATER = uuid.uuid4()  # full row, then a later batch with only a hash
META_LATER = uuid.uuid4()  # full row, then a later batch with only metadata
FREE = {"plan": "free"}


@pytest.fixture(scope="module")
def owned_db():
    pytest.importorskip("clickhouse_connect")
    from conftest import (
        _ch_test_apply_v2_schema,
        _ch_test_native_client,
        _ch_test_owned_database,
    )

    with _ch_test_owned_database("test_end_users_keep_hash_") as database:
        _ch_test_apply_v2_schema(database)
        with _ch_test_native_client(database=database) as client:
            insert = f"INSERT INTO end_users ({', '.join(_END_USER_COLUMNS)}) VALUES"
            # Each INSERT is its own part, in ingest order.
            for batch in (
                [
                    _eu(FULL, user_id_hash="H1", metadata=PRO),
                    _eu(BARE_FIRST, metadata={}),
                    _eu(HASH_LATER, user_id_hash="H1", metadata=PRO),
                    _eu(META_LATER, user_id_hash="H1", metadata=PRO),
                ],
                [
                    _eu(FULL, metadata={}),
                    _eu(BARE_FIRST, user_id_hash="H1", metadata=PRO),
                    _eu(HASH_LATER, user_id_hash="H2", metadata={}),
                    _eu(META_LATER, metadata=FREE),
                ],
                [_eu(ONLY_BARE, metadata={})],
                [_eu(ONLY_BARE, metadata={})],
            ):
                client.execute(insert, [_curated_end_user_to_row(eu) for eu in batch])
            client.execute("OPTIMIZE TABLE end_users FINAL")
            client.database_name = database
            yield client


@pytest.fixture
def reader(monkeypatch, owned_db):
    from conftest import _open_ch_test_http_client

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
    eu_reader._reset_client()
    monkeypatch.setattr(eu_reader, "get_v2_config", lambda: config)
    yield eu_reader
    eu_reader._reset_client()


@pytest.mark.integration
def test_identity_only_span_keeps_stored_hash_and_metadata_after_merge(
    owned_db, reader
):
    got = reader.resolve_end_user_fields(
        [FULL, BARE_FIRST, ONLY_BARE], project_ids=[str(PROJECT)]
    )
    stored = dict(
        owned_db.execute(
            "SELECT toString(end_user_id), metadata FROM end_users FINAL "
            "WHERE project_id = %(p)s",
            {"p": PROJECT},
        )
    )

    assert got[str(FULL)]["user_id_hash"] == "H1"
    assert got[str(BARE_FIRST)]["user_id_hash"] == "H1"
    assert got[str(ONLY_BARE)]["user_id"] == f"user-{ONLY_BARE}"
    assert got[str(ONLY_BARE)]["user_id_hash"] is None
    assert stored[str(FULL)] == '{"plan": "pro"}'
    assert stored[str(BARE_FIRST)] == '{"plan": "pro"}'
    assert stored[str(ONLY_BARE)] == "{}"


@pytest.mark.integration
@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "end_users is a whole-row RMT: a later batch carrying only one of hash /"
        " metadata still writes the other as ''/'{}' at now() and erases it"
    ),
)
def test_one_field_span_in_later_batch_keeps_the_other_field(owned_db):
    stored = {
        end_user_id: (user_id_hash, metadata)
        for end_user_id, user_id_hash, metadata in owned_db.execute(
            "SELECT toString(end_user_id), user_id_hash, metadata "
            "FROM end_users FINAL WHERE project_id = %(p)s",
            {"p": PROJECT},
        )
    }

    assert stored[str(HASH_LATER)] == ("H2", '{"plan": "pro"}')
    assert stored[str(META_LATER)] == ("H1", '{"plan": "free"}')
