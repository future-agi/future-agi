"""Copies of spans in TrajectDB, and a record of what was asked about them.

For tests of whose copy of a span a read serves. The rows are stored for real,
so the project scope that keeps another copy out is TrajectDB's, not that of a
fake; the record says which projects a statement named at all.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from tracer.models.project import Project
from tracer.services.trajectdb.client import TrajectDbClient
from tracer.tests._tdb_seed import seed_spans

_UUID = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)
_WRITTEN = datetime(2026, 9, 23, tzinfo=UTC)


def written_at(version: int) -> datetime:
    """When the row with this ``_version`` was written: the copy with the
    highest one is the newest, in whatever order the rows are stored."""
    return _WRITTEN + timedelta(seconds=version)


class StoredCopies:
    """Rows of ``spans``, one per project and span, and the statements sent.

    ``rows.append(row)`` stores one more. ``calls`` holds ``(sql, params)`` of
    every read since it was last cleared.
    """

    def __init__(self, monkeypatch: Any, rows: Iterable[dict[str, Any]] = ()) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rows = _Rows()
        for row in rows:
            self.rows.append(row)
        send = TrajectDbClient.query

        def query(client, sql, params=None, *args, **kwargs):
            self.calls.append((sql, dict(params or {})))
            return send(client, sql, params, *args, **kwargs)

        monkeypatch.setattr(TrajectDbClient, "query", query)

    def projects(self, containing: str = "") -> set[str]:
        """The projects any statement named, in its text or its values. With
        ``containing``, of the statements with that text."""
        named: set[str] = set()
        for sql, params in self.calls:
            if containing in sql:
                named.update(_UUID.findall(sql))
                named.update(_UUID.findall(json.dumps(params, default=str)))
        # Every other manager leaves the hidden simulation projects out.
        found = Project._base_manager.filter(id__in=named)
        return {str(project_id) for project_id in found.values_list("id", flat=True)}


class _Rows:
    def __init__(self) -> None:
        self._stored: list[dict[str, Any]] = []

    def __iter__(self) -> Iterator[dict[str, Any]]:
        return iter(self._stored)

    def append(self, row: dict[str, Any]) -> None:
        written = written_at(row["_version"])
        span = {key: value for key, value in row.items() if key != "_version"}
        seed_spans([{**span, "created_at": written, "updated_at": written}])
        self._stored.append(row)
