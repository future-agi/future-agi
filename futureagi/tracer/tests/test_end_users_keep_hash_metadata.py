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
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from tracer.utils.trace_ingestion import _resolve_end_user_ids

PROJECT = uuid.uuid4()
ORG = uuid.uuid4()
PRO = {"plan": "pro"}
EPOCH_YEAR = 1970


# ── Writer: version of a row without hash and metadata ─────────────────────


# Shared with the Go writer (fi-collector/pkg/curatedwriter/curatedwriter_test.go);
# relative to the repository root, three levels above futureagi/tracer/tests/.
SHARED_CASES = (
    Path(__file__).resolve().parents[3]
    / "fi-collector/pkg/curatedwriter/testdata/end_user_carries.json"
)


def _shared_cases() -> list[dict]:
    return json.loads(SHARED_CASES.read_text(encoding="utf-8"))["cases"]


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


