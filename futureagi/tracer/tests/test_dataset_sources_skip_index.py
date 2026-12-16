"""Pinned-ID previews prune by the ID bloom indexes under FINAL.

Pinned IDs carry no time window, so without skip indexes the ``spans FINAL``
read merges every part across full retention. ClickHouse 25.3 disables skip
indexes under FINAL by default; the shared reader setting turns them back on.
That setting is only safe without an ``is_deleted`` predicate: ``is_deleted``
changes across versions and has a minmax index, which could prune the newest
version. The ReplacingMergeTree(_version, is_deleted) engine already drops
deleted rows under FINAL.
"""

from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from tracer.services.clickhouse.v2.span_reader import _FINAL_SKIP_INDEX_SETTINGS
from tracer.services.dataset_sources import preview_sources

PROJECT = SimpleNamespace(id="project", organization_id="org")


def _query(options):
    reader = MagicMock()
    reader._client.query.return_value = SimpleNamespace(result_rows=[])
    with patch(
        "tracer.services.dataset_sources.get_reader", return_value=nullcontext(reader)
    ):
        preview_sources(PROJECT, {"failures_only": False, **options})
    call = reader._client.query.call_args
    return call.args[0], call.kwargs


@pytest.mark.parametrize(
    "options",
    [
        {"source_kind": "spans", "span_ids": ["span-1"]},
        {"source_kind": "traces", "trace_ids": ["trace-1"]},
        {"source_kind": "sessions", "session_ids": ["session-1"]},
    ],
)
def test_pinned_preview_enables_skip_indexes_without_is_deleted(options):
    sql, kwargs = _query(options)
    assert kwargs.get("settings") == _FINAL_SKIP_INDEX_SETTINGS
    assert _FINAL_SKIP_INDEX_SETTINGS == {"use_skip_indexes_if_final": 1}
    assert "is_deleted" not in sql
    assert "spans FINAL" in sql
    assert "project_id = %(project)s" in sql and "org_id = %(org)s" in sql


def test_discovery_preview_keeps_its_window_and_soft_delete_predicate():
    sql, kwargs = _query({"source_kind": "traces"})
    assert "is_deleted = 0" in sql
    assert "start_time >= %(since)s" in sql
    assert "settings" not in kwargs
