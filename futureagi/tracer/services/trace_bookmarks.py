"""Project-scoped trace bookmarks for Observe lists and graphs."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

TRACE_BOOKMARK_FILTER_MAX_IDS = 5000


def bookmarked_trace_pairs(
    project_ids: list[str], *, limit: int = TRACE_BOOKMARK_FILTER_MAX_IDS
) -> tuple[list[tuple[str, str]], bool]:
    """Return the newest live bookmarks and whether the scope was truncated."""
    from tracer.models.trace import TraceOverlay

    pairs = list(
        TraceOverlay.objects.filter(
            project_id__in=project_ids, bookmarked=True, deleted=False
        )
        .order_by("-updated_at", "project_id", "trace_id")
        .values_list("project_id", "trace_id")[: limit + 1]
    )
    return [(str(p), str(t)) for p, t in pairs[:limit]], len(pairs) > limit


def is_span_bookmark_filter(item: object) -> bool:
    if not isinstance(item, dict):
        return False
    if (item.get("column_id") or item.get("columnId")) != "trace_bookmarked":
        return False
    config = item.get("filter_config")
    if isinstance(config, dict) and config.get("col_type") == "SPAN_ATTRIBUTE":
        return False  # A raw attribute can have the same name.
    if (
        item.get("column_id") == "trace_bookmarked"
        and isinstance(config, dict)
        # The filter panel writes a native filter back as SYSTEM_METRIC.
        and (config.get("col_type") or config.get("colType") or "NORMAL")
        in {"NORMAL", "SYSTEM_METRIC"}
        and config.get("filter_type") == "boolean"
        and config.get("filter_op") == "equals"
        and config.get("filter_value") is True
    ):
        return True

    from tracer.services.clickhouse.query_builders.latest_filter_predicates import (
        UnsupportedFilterShapeError,
    )

    raise UnsupportedFilterShapeError("Unsupported span bookmark filter")


@dataclass(frozen=True)
class SpanGraphBookmarks:
    """One authorized read. None is unfiltered, an empty tuple matches nothing."""

    pairs: tuple[tuple[str, str], ...] | None = None

    @property
    def digest(self) -> str | None:
        if self.pairs is None:
            return None
        encoded = json.dumps(self.pairs, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()[:32]

    @property
    def identity_fields(self) -> dict[str, str]:
        digest = self.digest
        return {} if digest is None else {"bookmark_digest": digest}

    def expand(self, filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Only the single-project ClickHouse statement needs the trace IDs."""
        if self.pairs is None:
            return filters
        return [
            *(item for item in filters if not is_span_bookmark_filter(item)),
            {
                "column_id": "trace_id",
                "filter_config": {
                    "filter_type": "text",
                    "filter_op": "in",
                    "filter_value": [trace_id for _, trace_id in self.pairs],
                },
            },
        ]
