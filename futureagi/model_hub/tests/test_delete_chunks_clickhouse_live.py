"""Check which stored chunks remain after a file is removed."""

from types import SimpleNamespace
from uuid import UUID

import pytest

from agentic_eval.core.embeddings import embedding_manager
from conftest import _ch_test_native_client, _ch_test_owned_database

pytestmark = pytest.mark.integration

_KB = UUID(int=1)
_FILE = r"notes\Finch's.txt"
_ORG = "org-a"


@pytest.fixture
def live_chunks(monkeypatch):
    with (
        _ch_test_owned_database("test_delete_chunks_") as database,
        _ch_test_native_client(database=database, settings={"mutations_sync": 2}) as ch,
    ):
        ch.execute(
            "CREATE TABLE kb_chunks (id UInt8, eval_id UUID, "
            "metadata Nested(key String, value Nullable(String))) "
            "ENGINE = MergeTree ORDER BY id"
        )
        keys = ["file_id", "organization_id"]
        ch.execute(
            "INSERT INTO kb_chunks (id, eval_id, metadata.key, metadata.value) VALUES",
            [
                (1, _KB, keys, [_FILE, _ORG]),
                (2, _KB, keys, [_FILE, _ORG]),
                (3, UUID(int=2), keys, [_FILE, _ORG]),
                (4, _KB, keys, ["notesFinch's.txt", _ORG]),
                (5, _KB, keys, [_FILE, "org-b"]),
            ],
        )
        monkeypatch.setattr(
            embedding_manager, "ClickHouseVectorDB", lambda: SimpleNamespace(client=ch)
        )
        yield embedding_manager.EmbeddingManager(), ch


@pytest.mark.parametrize(
    ("kb_id", "file_id", "organization_id", "expected_ids"),
    [
        pytest.param(_KB, _FILE, _ORG, [3, 4, 5], id="matching-file"),
        pytest.param(UUID(int=3), _FILE, _ORG, [1, 2, 3, 4, 5], id="absent-kb"),
        pytest.param(_KB, "notes.txt", _ORG, [1, 2, 3, 4, 5], id="absent-file"),
        pytest.param(_KB, _FILE, "org-c", [1, 2, 3, 4, 5], id="absent-org"),
    ],
)
def test_delete_chunks_keeps_exact_remaining_ids(
    live_chunks, kb_id, file_id, organization_id, expected_ids
):
    manager, ch = live_chunks
    query = "SELECT id FROM kb_chunks ORDER BY id"
    assert [row_id for (row_id,) in ch.execute(query)] == [1, 2, 3, 4, 5]

    manager.delete_chunks(
        file_id=file_id,
        kb_id=kb_id,
        table_name="kb_chunks",
        organization_id=organization_id,
    )

    assert [row_id for (row_id,) in ch.execute(query)] == expected_ids
