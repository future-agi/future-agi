"""Live TrajectDB tests for ``EmbeddingManager.soft_delete_file_chunks``.

``soft_delete_file_chunks`` tombstones (``is_deleted = 1``) one knowledge-base
file's chunks, scoped by the knowledge base (``eval_id``), the ``file_id`` and
the ``organization_id``. These tests run it against a TrajectDB of their own and
check which rows stay live:

* normal ids tombstone exactly the matching rows while sibling file, knowledge
  base and organization rows stay live;
* ids carrying quotes, backslashes or SQL fragments never reach other rows or
  tenants;
* empty ids raise ``ValueError`` without touching any row;
* a missing table is a no-op.

The last tests index dataset rows and a file into the same table through
``KBIndexer`` and check which chunks a repeated indexing leaves live.
"""

from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

from agentic_eval.core.database import tdb_vector
from agentic_eval.core.embeddings import embedding_manager
from model_hub.utils import kb_indexer
from tracer.services.trajectdb.query_builders.tests.live_server import trajectdb

TABLE = "syn"
VECTOR = [1.0] + [0.0] * 383


@pytest.fixture(scope="module")
def server():
    with trajectdb("kb-chunks") as client:
        yield client


@pytest.fixture
def live_kb(server, monkeypatch):
    """An EmbeddingManager on the module's server, with an empty chunk table."""
    config = {"url": server._base_url, "api_key": "", "database": "default"}
    monkeypatch.setattr(tdb_vector, "get_trajectdb_config", lambda: dict(config))
    monkeypatch.setattr(
        embedding_manager,
        "model_manager",
        SimpleNamespace(_use_serving=True, text_model=lambda text: VECTOR),
    )
    monkeypatch.setattr(embedding_manager, "serving_available", lambda: True)
    manager = embedding_manager.EmbeddingManager()
    manager.db_client.drop_table(TABLE)
    manager.db_client.create_table(TABLE)
    yield SimpleNamespace(manager=manager, db=manager.db_client)
    manager.db_client.close()


def _insert(kb, *, eval_id: str, file_id: str, organization_id: str) -> str:
    return kb.db.upsert_vector(
        TABLE,
        eval_id,
        VECTOR,
        {
            "file_id": file_id,
            "organization_id": organization_id,
            "chunk_id": str(uuid.uuid4()),
        },
        unique_keys=[],
    )


def _live_ids(kb) -> set[str]:
    """Every row a read returns: the store hides a tombstoned one."""
    return {row[0] for row in kb.db.execute_read(f"SELECT id FROM {TABLE}")}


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
    assert _live_ids(live_kb) == rows.all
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

    assert _live_ids(live_kb) == tenants.others


def test_soft_delete_file_chunks_accepts_uuid_objects(live_kb, tenants):
    live_kb.manager.soft_delete_file_chunks(
        file_id=uuid.UUID(tenants.file_1),
        kb_id=uuid.UUID(tenants.kb_a),
        table_name=TABLE,
        organization_id=uuid.UUID(tenants.org_1),
    )

    assert _live_ids(live_kb) == tenants.others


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

    # Every id is a bound text parameter, so a mangled one matches zero rows.
    assert live_kb.manager.soft_delete_file_chunks(table_name=TABLE, **ids) is None

    assert _live_ids(live_kb) == tenants.all


@pytest.mark.parametrize(
    "quoted_file",
    ["report'; DROP TABLE syn; --.pdf", "dir\\' OR '1'='1"],
)
def test_soft_delete_file_chunks_with_a_quoted_id_leaves_every_other_row(
    live_kb, tenants, quoted_file
):
    """A file id is bound, not written into the statement, so one that carries
    quotes reaches no other file, KB or organization. A backslash in it is read
    as an escape, which misses the row itself. Real file ids are UUIDs."""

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

    assert _live_ids(live_kb) - {quoted_row} == tenants.all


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

    assert _live_ids(live_kb) == tenants.all


def test_soft_delete_file_chunks_on_a_missing_table_is_a_no_op(live_kb, tenants):
    live_kb.manager.soft_delete_file_chunks(
        file_id=tenants.file_1,
        kb_id=tenants.kb_a,
        table_name="kb_chunks_missing",
        organization_id=tenants.org_1,
    )

    assert _live_ids(live_kb) == tenants.all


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
        kb.db.execute_read(
            f"SELECT eval_id, chunk_text FROM {TABLE} WHERE is_deleted = 0"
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

    # Deleting the whole knowledge base removes both kinds of its chunks.
    live_kb.manager.delete_kb_chunks(ids.kb, TABLE, ids.org)
    assert _live_texts(live_kb) == [(ids.other_kb, "first row")]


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
