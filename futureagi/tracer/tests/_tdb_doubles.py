"""TrajectDB clients for tests: one that records what it runs on the test
server, and one that answers from the test.

Prefer ``RecordingClient`` with rows from ``_tdb_seed``: it proves what the
statement returns. ``AnsweringClient`` is for tests of what happens to the rows
afterwards, and of failures the server cannot be made to give::

    client = RecordingClient()
    read_trace_detail(analytics=TrajectDbQueryService(client), ...)
    assert "input" not in client.calls[0][0]
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any

from tracer.services.trajectdb.client import (
    TrajectDbClient,
    TrajectDbQueryResult,
    get_trajectdb_client,
)


def query_result(
    rows: Iterable[Mapping[str, Any]] | Iterable[Sequence[Any]],
    columns: Sequence[str] = (),
) -> TrajectDbQueryResult:
    """The client's answer with these rows, dicts or tuples of ``columns``.
    Without ``columns`` they are the keys of the first dict."""
    found = list(rows)
    names = tuple(columns) or (tuple(found[0]) if found else ())
    values = [
        tuple(row[name] for name in names) if isinstance(row, Mapping) else tuple(row)
        for row in found
    ]
    return TrajectDbQueryResult(
        columns=names,
        column_types=("String",) * len(names),
        rows=values,
        row_count=len(values),
        elapsed_ms=0.0,
        rows_read=len(values),
        bytes_read=None,
        query_id="test",
    )


class RecordingClient:
    """The test server's client, with every ``(sql, params)`` it was given."""

    def __init__(self, client: TrajectDbClient | None = None) -> None:
        self._client = client or get_trajectdb_client()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def query(
        self, sql: str, params: Mapping[str, Any] | None = None, **options: Any
    ) -> TrajectDbQueryResult:
        self.calls.append((sql, dict(params or {})))
        return self._client.query(sql, params, **options)


class AnsweringClient:
    """Answers each statement with the rows ``answer(sql, params)`` returns, or
    raises what it raises."""

    def __init__(
        self, answer: Callable[[str, dict[str, Any]], Iterable[Any]]
    ) -> None:
        self._answer = answer
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.options: list[dict[str, Any]] = []

    def query(
        self, sql: str, params: Mapping[str, Any] | None = None, **options: Any
    ) -> TrajectDbQueryResult:
        bound = dict(params or {})
        self.calls.append((sql, bound))
        self.options.append(options)
        answer = self._answer(sql, bound)
        return (
            answer if isinstance(answer, TrajectDbQueryResult) else query_result(answer)
        )
