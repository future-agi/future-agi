import json
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from agentcc.services.cost_pricing import is_unpriced_log, log_cost_source
from tfc.services.csv_export import DEFAULT_MAX_EXPORT_ROWS, ExportColumn, ExportService

CSV_COLUMNS = [
    "started_at",
    "request_id",
    "model",
    "provider",
    "status_code",
    "latency_ms",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cost",
    "cost_source",
    "is_error",
    "error_message",
    "cache_hit",
    "fallback_used",
    "guardrail_triggered",
    "user_id",
    "session_id",
    "routing_strategy",
]

MAX_EXPORT_ROWS = DEFAULT_MAX_EXPORT_ROWS


def _csv_cell(log, col):
    if col == "cost_source":
        return log_cost_source(log)
    if col == "cost" and is_unpriced_log(log):
        return ""
    return getattr(log, col, "")


def _json_field(log, col):
    if col == "cost_source":
        return log_cost_source(log) or None
    if col == "cost" and is_unpriced_log(log):
        return None
    val = getattr(log, col, "")
    if hasattr(val, "isoformat"):
        return val.isoformat()
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, (int, float, bool)):
        return val
    return str(val) if val is not None else None


def _column_extractor(col: str) -> Callable[[Any], Any]:
    def _extract(log: Any) -> Any:
        return _csv_cell(log, col)

    return _extract


def _export_column_specs() -> list[ExportColumn]:
    return [
        ExportColumn(header=col, source=_column_extractor(col)) for col in CSV_COLUMNS
    ]


def export_csv(queryset):
    """Generator that yields CSV rows from a request log queryset."""
    service = ExportService(max_rows=MAX_EXPORT_ROWS, escape_cells=True)
    yield from service.stream_csv(
        queryset.iterator(chunk_size=1000),
        _export_column_specs(),
    )


def export_json(queryset):
    """Generator that yields a request log queryset as one JSON array, row by row.

    An export that stops early leaves the array open, so a reader sees that it
    is not complete.
    """
    before_row = "[\n"
    for log in queryset.iterator(chunk_size=1000):
        row = {col: _json_field(log, col) for col in CSV_COLUMNS}
        yield before_row + json.dumps(row)
        before_row = ",\n"
    yield "[]\n" if before_row == "[\n" else "\n]\n"
