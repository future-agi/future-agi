from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime

import pytest

from tracer.services.clickhouse.v2 import span_writer, trace_writer
from tracer.services.clickhouse.v2.adapter import CH_INSERT_COLUMNS, adapt

PROJECT_ID = "11111111-1111-4111-8111-111111111111"
TRACE_ID = "33333333-3333-4333-8333-333333333333"
START = datetime(2026, 5, 1, 12, 30, tzinfo=UTC)


def _pg_row(metadata):
    return {
        "id": str(uuid.uuid4()),
        "project_id": PROJECT_ID,
        "trace_id": TRACE_ID,
        "name": "span",
        "observation_type": "SPAN",
        "start_time": START,
        "updated_at": START,
        "metadata": metadata,
    }


@pytest.mark.unit
@pytest.mark.parametrize(
    "bad_metadata",
    [
        ["a", "b"],
        "plain-string",
        123,
        True,
        "[1, 2, 3]",
        "{not-json}",
        None,
        "",
    ],
)
def test_adapt_normalizes_non_object_metadata_to_empty_json_object(bad_metadata):
    row = adapt(_pg_row(bad_metadata))
    assert row.metadata == "{}"
    assert isinstance(json.loads(row.metadata), dict)


@pytest.mark.unit
@pytest.mark.parametrize(
    ("valid_metadata", "expected"),
    [
        ({"env": "prod", "tier": 2}, {"env": "prod", "tier": 2}),
        ('{"env": "prod"}', {"env": "prod"}),
        (b'{"env": "staging"}', {"env": "staging"}),
    ],
)
def test_adapt_preserves_object_metadata(valid_metadata, expected):
    row = adapt(_pg_row(valid_metadata))
    assert json.loads(row.metadata) == expected


@pytest.mark.unit
def test_mirror_batch_with_non_object_metadata_inserts_valid_json_objects(monkeypatch):
    monkeypatch.setenv("CH25_SPAN_DUAL_WRITE", "true")
    inserted = []

    class _FakeCH:
        def insert(self, table, rows, column_names=None, **kwargs):
            inserted.append((table, list(rows), list(column_names or ())))

    monkeypatch.setattr(trace_writer, "_get_client", lambda: _FakeCH())

    batch = [_pg_row(["not", "an", "object"]), _pg_row({"ok": True})]
    assert span_writer.mirror_spans_to_clickhouse(batch) is True
    assert len(inserted) == 1
    table, rows, columns = inserted[0]
    assert table == "spans"
    assert len(rows) == 2
    meta_idx = columns.index("metadata")
    assert CH_INSERT_COLUMNS[meta_idx] == "metadata"
    assert json.loads(rows[0][meta_idx]) == {}
    assert json.loads(rows[1][meta_idx]) == {"ok": True}
