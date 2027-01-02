import json
import re
from collections.abc import Callable, Collection, Sequence
from decimal import Decimal
from typing import Any

from agentcc.models.mcp_tool_call import GUARDRAIL_BLOCK_CODES
from agentcc.models.request_log import RequestLogTag
from agentcc.services.cost_pricing import is_cost_unknown_log, log_cost_source
from agentcc.services.failed_attempts import failed_attempts, failed_attempts_text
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
    # New columns go at the end, so a file read by position keeps working.
    "application",
    "service",
    "agent_id",
    "agent_step",
    "agent_run_id",
    "api_key_id",
    "api_key_name",
    "billing_mode",
    "credential_type",
    "attempt_count",
    "failed_attempts",
    "error_category",
    "mcp_tool",
    "denied_by",
]

# Columns read from the request's metadata: the caller's application and
# service tags, and the name the API key had when the request was made.
_METADATA_COLUMNS = {
    "application": RequestLogTag.APPLICATION.value,
    "service": RequestLogTag.SERVICE.value,
    "api_key_name": "auth_key_name",
}

# Metadata arrives as text, a number too, in the form the caller wrote it.
_NEGATIVE_NUMBER = re.compile(r"-([0-9]+(\.[0-9]*)?|\.[0-9]+)([eE][+-]?[0-9]{1,3})?")

MAX_EXPORT_ROWS = DEFAULT_MAX_EXPORT_ROWS


def _metadata_value(log, name):
    metadata = getattr(log, "metadata", None)
    return metadata.get(name) if isinstance(metadata, dict) else None


def _error_category(log):
    """The column, or for a row stored before the column existed its metadata,
    as the Logs filter reads it."""
    category = getattr(log, "error_category", None)
    return _metadata_value(log, "error_category") if category is None else category


def _refused_tool(log):
    """The tool of a refused call. The gateway does not reserve this name in the
    metadata, so on any other row it is what the caller wrote there."""
    return _metadata_value(log, "mcp_tool") if _is_denied(log) else None


def _denied_by(log):
    """Who refused a tool call. The gateway records "policy" for a guardrail too;
    the error code tells them apart, as in the Logs table."""
    if not _is_denied(log):
        return None
    if getattr(log, "error_code", None) in GUARDRAIL_BLOCK_CODES:
        return "guardrail"
    return _metadata_value(log, "denied_by")


def _is_denied(log):
    return _error_category(log) == "denied"


def _attempt_count(log):
    """None for a row stored before attempts were recorded: its 1 is the
    column's default and counts nothing. The Logs table shows a dash there."""
    if not getattr(log, "generation_id", None):
        return None
    return getattr(log, "attempt_count", None)


# Columns that take more than one field of the row, the same in both formats.
_READ_COLUMNS: dict[str, Callable[[Any], Any]] = {
    "attempt_count": _attempt_count,
    "error_category": _error_category,
    "mcp_tool": _refused_tool,
    "denied_by": _denied_by,
}


def _csv_cell(log, col):
    if col == "cost_source":
        return log_cost_source(log)
    if col == "cost" and is_cost_unknown_log(log):
        return ""
    if col == "failed_attempts":
        return failed_attempts_text(log)
    if col in _READ_COLUMNS:
        return _cell(_READ_COLUMNS[col](log))
    if col in _METADATA_COLUMNS:
        return _cell(_metadata_value(log, _METADATA_COLUMNS[col]))
    return getattr(log, col, "")


def _cell(value):
    return json.dumps(value) if isinstance(value, (dict, list)) else value


class _NumberAsWritten(Decimal):
    """A number whose cell keeps the text it was stored as: 1e-7 stays 1e-7."""

    text: str

    def __new__(cls, text: str) -> "_NumberAsWritten":
        number = super().__new__(cls, text)
        number.text = text
        return number

    def __str__(self) -> str:
        return self.text


def _json_field(log, col):
    if col == "cost_source":
        return log_cost_source(log) or None
    if col == "cost" and is_cost_unknown_log(log):
        return None
    if col == "failed_attempts":
        return failed_attempts(log)
    if col in _READ_COLUMNS:
        return _READ_COLUMNS[col](log)
    if col in _METADATA_COLUMNS:
        return _metadata_value(log, _METADATA_COLUMNS[col])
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


def _property_extractor(name: str, *, is_number: bool) -> Callable[[Any], Any]:
    def _extract(log: Any) -> Any:
        value = _cell(_metadata_value(log, name))
        # As a number, so that the protection against formulas does not put an
        # apostrophe in front of a negative one.
        if is_number and isinstance(value, str) and _NEGATIVE_NUMBER.fullmatch(value):
            return _NumberAsWritten(value)
        return value

    return _extract


def _export_column_specs(
    property_names: Sequence[str], number_names: Collection[str]
) -> list[ExportColumn]:
    return [
        ExportColumn(header=col, source=_column_extractor(col)) for col in CSV_COLUMNS
    ] + [
        ExportColumn(
            header=f"metadata.{name}",
            source=_property_extractor(name, is_number=name in number_names),
        )
        for name in property_names
    ]


def export_csv(
    queryset,
    property_names: Sequence[str] = (),
    *,
    number_names: Collection[str] = (),
    escape_cells: bool = True,
):
    """Generator that yields CSV rows from a request log queryset.

    ``property_names`` are the organization's custom properties; each is a
    ``metadata.<name>`` column after the fixed ones. ``number_names`` are those
    declared as numbers. ``escape_cells`` off writes every value as it is, for a
    program.
    """
    service = ExportService(max_rows=MAX_EXPORT_ROWS, escape_cells=escape_cells)
    yield from service.stream_csv(
        queryset.iterator(chunk_size=1000),
        _export_column_specs(property_names, number_names),
    )


def export_json(queryset, property_names: Sequence[str] = ()):
    """Generator that yields a request log queryset as one JSON array, row by row.

    ``property_names`` are the organization's custom properties, held in each
    row's ``metadata`` object. An export that stops early leaves the array open,
    so a reader sees that it is not complete.
    """
    before_row = "[\n"
    for log in queryset.iterator(chunk_size=1000):
        row = {col: _json_field(log, col) for col in CSV_COLUMNS}
        row["metadata"] = {name: _metadata_value(log, name) for name in property_names}
        yield before_row + json.dumps(row)
        before_row = ",\n"
    yield "[]\n" if before_row == "[\n" else "\n]\n"
