"""The root spans of one project, for scoring traces that were already sent."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from tracer.services.trajectdb.query_service import TrajectDbQueryService
from tracer.services.trajectdb.span_reader import ROOT_SQL, SpanReadScope, to_ns
from tracer.services.trajectdb.trace_detail_reads import (
    TRACE_DETAIL_DEADLINE_MS,
    DetailReader,
)

MAX_ATTRIBUTE_FILTERS = 10
_FIELDS = (
    "name",
    "status",
    "status_message",
    "latency_ms",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "input",
    "output",
    "attributes_extra",
    "attrs_string",
    "attrs_number",
    "attrs_bool",
)


@dataclass(frozen=True)
class AttributeEquals:
    """The span's text or number attribute ``key`` is ``value``."""

    key: str
    value: str


def read_project_root_spans(
    *,
    analytics: TrajectDbQueryService | None = None,
    project_id: str,
    start: datetime | None = None,
    end: datetime | None = None,
    filters: tuple[AttributeEquals, ...] = (),
    limit: int,
    deadline_ms: int = TRACE_DETAIL_DEADLINE_MS,
) -> list[dict[str, Any]]:
    """The live root spans that started in ``[start, end)`` and match every
    filter, the oldest first, at most ``limit``.

    A caller asks for its cap plus one. When ``limit`` spans match, the rows hold
    only ``trace_id``, ``id`` and ``start_time``: the selection is too large, and
    its content is not read. ``TraceDetailReadUnavailable`` when the read cannot
    be completed.
    """
    if not project_id:
        return []
    if len(filters) > MAX_ATTRIBUTE_FILTERS:
        raise ValueError("too many span filters")
    limit = max(1, int(limit))
    scope = SpanReadScope.of(project_id=project_id)
    params: dict[str, Any] = {}
    where = scope.where(params)
    for name, operator, bound in (("start", ">=", start), ("end", "<", end)):
        if bound is not None:
            where.append(f"start_ns {operator} {{{name}:Int64}}")
            params[name] = to_ns(bound)
    for number, item in enumerate(filters):
        params[f"key_{number}"] = item.key
        params[f"value_{number}"] = item.value
        where.append(
            f"toString(attributes[{{key_{number}:String}}]) = {{value_{number}:String}}"
        )
    reader = DetailReader(analytics, deadline_ms)
    index = reader.rows(
        ("project_id", "trace_id", "id", "start_time"),
        [*where, ROOT_SQL],
        params,
        tail=f"ORDER BY start_ns, trace_id, span_id LIMIT {limit}",
    )

    def oldest_first(row: dict[str, Any]) -> tuple[Any, ...]:
        return row["start_time"], row["trace_id"], row["id"]

    if len(index) >= limit:
        return [
            {key: row[key] for key in ("trace_id", "id", "start_time")}
            for row in sorted(index, key=oldest_first)
        ]
    rows = reader.load(scope, index, _FIELDS) if index else []
    return [
        {
            "trace_id": row["trace_id"],
            "id": row["id"],
            "start_time": row["start_time"],
            **{key: row[key] for key in _FIELDS if key != "attributes_extra"},
            "span_attributes": row["attributes_extra"],
        }
        for row in sorted(rows, key=oldest_first)
    ]


__all__ = ["MAX_ATTRIBUTE_FILTERS", "AttributeEquals", "read_project_root_spans"]
