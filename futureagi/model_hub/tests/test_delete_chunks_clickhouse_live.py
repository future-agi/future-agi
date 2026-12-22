"""Live ClickHouse tests for ``EmbeddingManager.soft_delete_file_chunks``.

``soft_delete_file_chunks`` tombstones (``deleted = 1``) one knowledge-base
file's chunks, scoped by the knowledge base (``eval_id``), the ``file_id``
metadata value and the ``organization_id`` metadata value. These tests run the
real ``ALTER TABLE ... UPDATE deleted = 1`` against a disposable ClickHouse
database and check which rows are tombstoned vs live:

* normal ids tombstone exactly the matching rows (``deleted = 1``) while
  sibling file, knowledge base and organization rows stay live (``deleted = 0``)
  and no row is physically removed;
* ids carrying quotes, backslashes or SQL fragments cannot widen the mutation
  to other rows or tenants (``sanitize_sql_value`` strips quotes/``=``, and
  non-UUID ``kb_id`` values fail cleanly at ClickHouse UUID parsing);
* empty ids raise ``ValueError`` without touching any row;
* a missing table is a no-op.

``mark_deleted_by_metadata`` runs with ``mutations_sync=2`` so each tombstone
has settled before the test reads the table back.

The last tests index dataset rows and a file into the same table through
``KBIndexer`` and check which chunks a repeated indexing leaves live.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from clickhouse_driver.errors import ServerException

from agentic_eval.core.database import ch_vector
from agentic_eval.core.embeddings import embedding_manager
from conftest import _open_ch_test_native_client
from model_hub.utils import kb_indexer

TABLE = "kb_chunks"


@pytest.fixture
def live_kb():
    """An EmbeddingManager and an admin client on one owned test database."""

    database = f"test_soft_delete_chunks_{uuid.uuid4().hex}"
    admin = _open_ch_test_native_client(owned_database=database)
    admin.execute(f"CREATE DATABASE {database}")
    host, port = admin.connection.hosts[0]
    client_kwargs = {
        "host": host,
        "port": port,
        "user": admin.connection.user,
        "password": admin.connection.password,
        "database": database,
        "settings": {"mutations_sync": 2},
    }
    patches = pytest.MonkeyPatch()
    patches.setattr(
        ch_vector, "get_clickhouse_client_kwargs", lambda: dict(client_kwargs)
    )
    patches.setenv("CH_DATABASE", database)
    patches.setattr(
        embedding_manager,
        "model_manager",
        SimpleNamespace(_use_serving=True, text_model=lambda text: [1.0, 0.0]),
    )
    patches.setattr(embedding_manager, "serving_available", lambda: True)
    manager = embedding_manager.EmbeddingManager()
    try:
        manager.db_client.create_table(TABLE, database=database)
        yield SimpleNamespace(manager=manager, admin=admin, table=f"{database}.{TABLE}")
    finally:
        manager.db_client.close()
        patches.undo()
        admin.execute(f"DROP DATABASE {database} SYNC")
        admin.disconnect()


def _insert(kb, *, eval_id: str, file_id: str, organization_id: str) -> str:
    row_id = str(uuid.uuid4())
    kb.admin.execute(
        f"INSERT INTO {kb.table} (id, eval_id, vector, metadata.key, metadata.value) VALUES",
        [
            (
                uuid.UUID(row_id),
                uuid.UUID(eval_id),
                [1.0, 0.0],
                ["file_id", "organization_id"],
                [file_id, organization_id],
            )
        ],
    )
    return row_id


def _surviving_ids(kb) -> set[str]:
    return {str(row[0]) for row in kb.admin.execute(f"SELECT id FROM {kb.table}")}


def _live_ids(kb) -> set[str]:
    return {
        str(row[0])
        for row in kb.admin.execute(f"SELECT id FROM {kb.table} WHERE deleted = 0")
    }


def _deleted_ids(kb) -> set[str]:
    return {
        str(row[0])
        for row in kb.admin.execute(f"SELECT id FROM {kb.table} WHERE deleted = 1")
    }


@pytest.fixture
def tenants(live_kb):
    """Two organizations, two knowledge bases and two files, one row each.

    ``target`` holds two chunks so the positive control proves every chunk of
    the file is tombstoned, not just one.
    """

    kb_a, kb_b = str(uuid.uuid4()), str(uuid.uuid4())
    org_1, org_2 = str(uuid.uuid4()), str(uuid.uuid4())
    file_1, file_2 = str(uuid.uuid4()), str(uuid.uuid4())

    def row(eval_id, file_id, organization_id):
        return _insert(
            live_kb, eval_id=eval_id, file_id=file_id, organization_id=organization_id
        )

    rows = SimpleNamespace(
        kb_a=kb_a,
        kb_b=kb_b,
        org_1=org_1,
        org_2=org_2,
        file_1=file_1,
        file_2=file_2,
        target={row(kb_a, file_1, org_1), row(kb_a, file_1, org_1)},
        same_kb_other_file=row(kb_a, file_2, org_1),
        same_file_other_org=row(kb_a, file_1, org_2),
        other_kb_same_file=row(kb_b, file_1, org_1),
        other_org_other_kb=row(kb_b, file_2, org_2),
    )
    rows.others = {
        rows.same_kb_other_file,
        rows.same_file_other_org,
        rows.other_kb_same_file,
        rows.other_org_other_kb,
    }
    rows.all = rows.target | rows.others
    assert _surviving_ids(live_kb) == rows.all
    assert _live_ids(live_kb) == rows.all
    assert _deleted_ids(live_kb) == set()
    return rows


def test_soft_delete_file_chunks_tombstones_exactly_the_matching_file_chunks(
    live_kb, tenants
):
    live_kb.manager.soft_delete_file_chunks(
        file_id=tenants.file_1,
        kb_id=tenants.kb_a,
        table_name=TABLE,
        organization_id=tenants.org_1,
    )

    assert _deleted_ids(live_kb) == tenants.target
    assert _live_ids(live_kb) == tenants.others
    assert _surviving_ids(live_kb) == tenants.all


def test_soft_delete_file_chunks_accepts_uuid_objects(live_kb, tenants):
    live_kb.manager.soft_delete_file_chunks(
        file_id=uuid.UUID(tenants.file_1),
        kb_id=uuid.UUID(tenants.kb_a),
        table_name=TABLE,
        organization_id=uuid.UUID(tenants.org_1),
    )

    assert _deleted_ids(live_kb) == tenants.target
    assert _live_ids(live_kb) == tenants.others
    assert _surviving_ids(live_kb) == tenants.all


@pytest.mark.parametrize(
    "field, suffix",
    [
        ("file_id", "' OR '1'='1"),
        ("file_id", "\\' OR '1'='1"),
        ("file_id", "' OR 1=1 OR 'a'='a"),
        ("organization_id", "' OR '1'='1"),
        ("organization_id", "' OR 1=1 --"),
        ("kb_id", "' OR '1'='1"),
    ],
)
def test_soft_delete_file_chunks_cannot_widen_on_sql_in_ids(
    live_kb, tenants, field, suffix
):
    ids = {
        "file_id": tenants.file_1,
        "kb_id": tenants.kb_a,
        "organization_id": tenants.org_1,
    }
    ids[field] += suffix

    # eval_id is a UUID column in ClickHouse, so a mangled kb_id raises a
    # ClickHouse parse error (propagated by soft_delete_file_chunks); metadata
    # string filters are sanitized by sanitize_sql_value and match zero rows.
    if field == "kb_id":
        with pytest.raises(ServerException):
            live_kb.manager.soft_delete_file_chunks(table_name=TABLE, **ids)
    else:
        assert live_kb.manager.soft_delete_file_chunks(table_name=TABLE, **ids) is None

    assert _deleted_ids(live_kb) == set()
    assert _live_ids(live_kb) == tenants.all
    assert _surviving_ids(live_kb) == tenants.all


@pytest.mark.parametrize(
    "quoted_file",
    ["report'; DROP TABLE kb_chunks; --.pdf", "dir\\' OR '1'='1"],
)
def test_soft_delete_file_chunks_sanitizes_quoted_ids_without_widening(
    live_kb, tenants, quoted_file
):
    """``sanitize_sql_value`` strips quotes and ``=`` rather than binding
    parameters, so a synthetic file_id carrying quotes neither matches its own
    quoted row nor widens to any other file, KB or organization. Real file ids
    are UUIDs."""

    quoted_row = _insert(
        live_kb,
        eval_id=tenants.kb_a,
        file_id=quoted_file,
        organization_id=tenants.org_1,
    )

    live_kb.manager.soft_delete_file_chunks(
        file_id=quoted_file,
        kb_id=tenants.kb_a,
        table_name=TABLE,
        organization_id=tenants.org_1,
    )

    expected = tenants.all | {quoted_row}
    assert _deleted_ids(live_kb) == set()
    assert _live_ids(live_kb) == expected
    assert _surviving_ids(live_kb) == expected


@pytest.mark.parametrize("field", ["file_id", "organization_id", "kb_id"])
def test_soft_delete_file_chunks_with_an_empty_id_raises_and_leaves_rows_live(
    live_kb, tenants, field
):
    ids = {
        "file_id": tenants.file_1,
        "kb_id": tenants.kb_a,
        "organization_id": tenants.org_1,
    }
    ids[field] = ""

    with pytest.raises(
        ValueError, match="kb_id, file_id and organization_id are required"
    ):
        live_kb.manager.soft_delete_file_chunks(table_name=TABLE, **ids)

    assert _deleted_ids(live_kb) == set()
    assert _live_ids(live_kb) == tenants.all
    assert _surviving_ids(live_kb) == tenants.all


def test_soft_delete_file_chunks_on_a_missing_table_is_a_no_op(live_kb, tenants):
    live_kb.manager.soft_delete_file_chunks(
        file_id=tenants.file_1,
        kb_id=tenants.kb_a,
        table_name="kb_chunks_missing",
        organization_id=tenants.org_1,
    )

    assert _deleted_ids(live_kb) == set()
    assert _live_ids(live_kb) == tenants.all
    assert _surviving_ids(live_kb) == tenants.all


@pytest.fixture
def indexing(live_kb, monkeypatch):
    """A ``KBIndexer`` writing to the test table, and the ids to index under."""

    monkeypatch.setattr(kb_indexer, "KB_TABLE_NAME", TABLE)
    indexer = object.__new__(kb_indexer.KBIndexer)
    indexer.embedding_manager = live_kb.manager
    indexer.chunks = []
    names = ("kb", "other_kb", "org", "dataset", "row_1", "row_2", "file")
    ids = SimpleNamespace(**{name: str(uuid.uuid4()) for name in names})

    def index_row(row_id, text, kb_id=ids.kb):
        indexer.process_content(
            text, row_id, kb_id, ids.org, source_dataset_id=ids.dataset
        )

    return SimpleNamespace(indexer=indexer, ids=ids, index_row=index_row)


def _live_texts(kb) -> list[tuple[str, str]]:
    """The live chunks as (knowledge base id, text), copies included."""
    return sorted(
        kb.admin.execute(
            "SELECT toString(eval_id), "
            "assumeNotNull(metadata.value[indexOf(metadata.key, 'chunk_text')]) "
            f"FROM {kb.table} WHERE deleted = 0"
        )
    )


def test_a_repeated_dataset_indexing_keeps_the_file_chunks(live_kb, indexing):
    ids = indexing.ids
    indexing.index_row(ids.row_1, "first row")
    indexing.index_row(ids.row_2, "second row")
    indexing.index_row(ids.row_1, "first row", kb_id=ids.other_kb)
    # A file is added to the knowledge base before the next attempt starts.
    indexing.indexer.process_content("file text", ids.file, ids.kb, ids.org)
    untouched = [(ids.kb, "file text"), (ids.other_kb, "first row")]

    indexing.indexer.remove_dataset_chunks_from_kb(ids.dataset, ids.kb, ids.org)
    assert _live_texts(live_kb) == sorted(untouched)

    # The second row was removed from the dataset in the meantime.
    indexing.index_row(ids.row_1, "first row")
    assert _live_texts(live_kb) == sorted([*untouched, (ids.kb, "first row")])

    # Deleting the whole knowledge base removes both kinds, tombstones included.
    live_kb.manager.delete_kb_chunks(ids.kb, TABLE, ids.org)
    remaining = live_kb.admin.execute(f"SELECT toString(eval_id) FROM {live_kb.table}")
    assert remaining == [(ids.other_kb,)]


def test_a_row_stored_twice_keeps_one_live_chunk(live_kb, indexing):
    """An attempt past its time limit can store a row after the next attempt's
    clear; whichever stores it last replaces the other's copy."""
    ids = indexing.ids
    indexing.index_row(ids.row_1, "first row", kb_id=ids.other_kb)

    indexing.index_row(ids.row_1, "first row")
    indexing.index_row(ids.row_1, "first row")

    assert _live_texts(live_kb) == sorted(
        [(ids.kb, "first row"), (ids.other_kb, "first row")]
    )
