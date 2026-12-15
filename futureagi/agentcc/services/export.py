import csv
import io
import json
from decimal import Decimal

from agentcc.services.cost_pricing import is_unpriced_log, log_cost_source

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

MAX_EXPORT_ROWS = 10_000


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


def export_csv(queryset):
    """Generator that yields CSV rows from a request log queryset."""
    buf = io.StringIO()
    writer = csv.writer(buf)

    # Header row
    writer.writerow(CSV_COLUMNS)
    buf.seek(0)
    yield buf.read()
    buf.seek(0)
    buf.truncate()

    for log in queryset.iterator(chunk_size=1000):
        writer.writerow([_csv_cell(log, col) for col in CSV_COLUMNS])
        buf.seek(0)
        yield buf.read()
        buf.seek(0)
        buf.truncate()


def export_json(queryset):
    """Generator that yields NDJSON lines from a request log queryset."""
    for log in queryset.iterator(chunk_size=1000):
        row = {col: _json_field(log, col) for col in CSV_COLUMNS}
        yield json.dumps(row) + "\n"
