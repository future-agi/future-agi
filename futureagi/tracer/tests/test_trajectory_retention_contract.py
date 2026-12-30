"""Cloud retention and the trajectory item store, checked in this repo's CI.

Retention policy is soft delete only: ClickHouse spans are never removed, and
trajectory items are never deleted, because a soft-deleted span can be
restored and its items must still resolve. Cloud retention
(ee.cloud.tasks.retention) works on Postgres rows; these tests fail if it
starts to write ClickHouse span versions or to remove ClickHouse span rows.
The private package carries related checks, but no CI runs its tests; these
run on every internal backend run, where the package is checked out.
"""

from __future__ import annotations

import ast
import inspect
import re

import pytest

_SPAN_WRITER_MODULES = (
    "tracer.services.trajectdb.writers.spans",
    "tracer.services.trajectdb.writers.traces",
)
_SPAN_REWRITE = re.compile(r"\b(INSERT\s+INTO|ALTER\s+TABLE)\s+spans\b", re.I)
_SPAN_DELETE = re.compile(r"\bDELETE\s+FROM\s+spans\b", re.I)


def _retention_tree():
    # The Cloud scheduler lives in the private ee/cloud tree, which fork CI
    # does not check out; these tests run wherever that tree exists.
    retention = pytest.importorskip(
        "ee.cloud.tasks.retention",
        reason="the Cloud retention scheduler ships in the private ee/cloud tree",
    )
    source = inspect.getsource(retention)
    return source, ast.parse(source)


def _imports(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            yield from (alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            yield node.module


def _string_literals(tree):
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield node.value
        elif isinstance(node, ast.JoinedStr):
            yield "".join(
                part.value
                for part in node.values
                if isinstance(part, ast.Constant) and isinstance(part.value, str)
            )


@pytest.mark.unit
def test_cloud_retention_never_rewrites_span_versions():
    """No new span version can replace created_at or the pointer columns."""
    _source, tree = _retention_tree()
    imported = [m for m in _imports(tree) if m.startswith(_SPAN_WRITER_MODULES)]
    assert not imported, imported
    assert not [s for s in _string_literals(tree) if _SPAN_REWRITE.search(s)]


@pytest.mark.unit
def test_cloud_retention_never_deletes_clickhouse_spans():
    """Soft delete only: no span row, and so no item it points at, is removed."""
    _source, tree = _retention_tree()
    assert not [s for s in _string_literals(tree) if _SPAN_DELETE.search(s)]
