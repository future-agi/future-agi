"""The root spans of a page of traces, such as one page of an experiment run."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import ROOT_SQL
from tracer.services.trajectdb.trace_detail_reads import (
    TRACE_DETAIL_DEADLINE_MS,
    DetailReader,
    detail_scope,
)

MAX_TRACES_PER_READ = 200
_ROOT_FIELDS = (
    "name",
    "parent_span_id",
    "attributes_extra",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
)


@dataclass(frozen=True)
class TraceRoot:
    """A trace as a list row needs it: its project, how many live spans it has,
    and its root span."""

    project_id: str
    span_count: int
    root: dict[str, Any]


def read_trace_roots(
    *,
    analytics: TrajectDbQueryService | None = None,
    project_ids: Iterable[str],
    wanted: Iterable[tuple[str, str | None]],
    deadline_ms: int = TRACE_DETAIL_DEADLINE_MS,
) -> dict[str, TraceRoot]:
    """``{trace_id: TraceRoot}`` for ``(trace id, recorded root span id)`` pairs.

    The root is the recorded span while it is live, else the trace's earliest
    span without a parent. Of several copies of a trace the one written last is
    used. A trace without a live root is absent. ``TraceDetailReadUnavailable``
    when the read cannot be completed.
    """
    scope = detail_scope(project_ids)
    recorded: dict[str, set[str]] = {}
    for trace_id, root_id in wanted:
        if trace_id:
            recorded.setdefault(str(trace_id), set()).update(
                [str(root_id)] if root_id else []
            )
    if scope.empty or not recorded:
        return {}
    if len(recorded) > MAX_TRACES_PER_READ:
        raise ValueError(f"at most {MAX_TRACES_PER_READ} traces in one read")
    reader = DetailReader(analytics, deadline_ms)
    index = reader.index(scope, "trace_id", list(recorded), fields=["version_ns"])
    projects = reader.newest_projects(index, key="trace_id")
    spans: dict[str, list[dict[str, Any]]] = {}
    for row in index:
        if projects.get(row["trace_id"]) == row["project_id"]:
            spans.setdefault(row["trace_id"], []).append(row)
    chosen = [
        row
        for trace_id, rows in spans.items()
        for row in rows
        if row["id"] in recorded[trace_id]
    ]
    roots = {row["trace_id"]: row for row in reader.load(scope, chosen, _ROOT_FIELDS)}
    rest = [row for tid, rows in spans.items() if tid not in roots for row in rows]
    parentless = reader.load(scope, rest, _ROOT_FIELDS, where=[ROOT_SQL])
    for row in sorted(parentless, key=lambda row: (row["start_time"], row["id"])):
        roots.setdefault(row["trace_id"], row)
    return {
        trace_id: TraceRoot(
            project_id=row["project_id"],
            span_count=len(spans[trace_id]),
            root={
                "project_id": row["project_id"],
                "trace_id": trace_id,
                "id": row["id"],
                "start_time": row["start_time"],
                "parent_span_id": row["parent_span_id"],
                "name": row["name"],
                "span_attributes": row["attributes_extra"],
                "attrs_string": row["attrs_string"],
                "attrs_number": row["attrs_number"],
                "attrs_bool": row["attrs_bool"],
            },
        )
        for trace_id, row in roots.items()
    }


__all__ = ["MAX_TRACES_PER_READ", "TraceRoot", "read_trace_roots"]
