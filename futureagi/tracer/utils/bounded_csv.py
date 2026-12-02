import csv
import io
import json
from collections.abc import Iterable, Mapping
from datetime import date, datetime
from typing import Any

from django.conf import settings
from django.http import HttpResponse

_CSV_FORMULA_TRIGGERS = ("=", "+", "-", "@", "\t", "\r")
# Keep synchronous trace CSV work to one already-qualified list hydration
# chunk. Span and session exports have smaller cursor-bounded caps because
# their filtered selectors may need several classify reads before hydration.
# These are bounded-page contracts, not all-row exports; callers disclose the
# remaining population with the terminal truncation row below.
BOUNDED_EXPORT_PAGE_SIZE = 100
BOUNDED_SPAN_EXPORT_PAGE_SIZE = 20
BOUNDED_SESSION_EXPORT_PAGE_SIZE = 20
# The span CSV export walks signed cursor pages of
# BOUNDED_SPAN_EXPORT_PAGE_SIZE under one shared request wall until the
# population ends or this many rows are written. Past the cap (or the wall) the
# file ends with the truncation row, never a silent partial file. Override with
# the TRACER_SPAN_EXPORT_MAX_ROWS Django setting.
DEFAULT_SPAN_EXPORT_MAX_ROWS = 1_000


def span_export_max_rows() -> int:
    """The documented row cap of one synchronous span CSV export."""

    return max(
        1,
        int(
            getattr(
                settings, "TRACER_SPAN_EXPORT_MAX_ROWS", DEFAULT_SPAN_EXPORT_MAX_ROWS
            )
        ),
    )


def escape_csv_formula(value: Any) -> Any:
    """Prefix a text cell that a spreadsheet would read as a formula."""
    if isinstance(value, str) and value.startswith(_CSV_FORMULA_TRIGGERS):
        return "'" + value
    return value


def _format_csv_cell(value: Any) -> Any:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(
            value,
            default=str,
            ensure_ascii=False,
            separators=(",", ":"),
            sort_keys=isinstance(value, dict),
        )
    return escape_csv_formula(value)


def _legacy_total_exceeds_rows(metadata: Mapping[str, Any], row_count: int) -> bool:
    """Whether a page without the bounded contract counted more rows.

    A legacy fallback page publishes only ``total_rows``. Without this check a
    population larger than the exported page would end with no marker.
    """

    if any(
        key in metadata
        for key in ("has_more", "total_rows_is_lower_bound", "query_complete")
    ):
        return False
    total_rows = metadata.get("total_rows")
    return (
        isinstance(total_rows, int)
        and not isinstance(total_rows, bool)
        and total_rows > row_count
    )


def bounded_page_csv_response(
    *,
    rows: Iterable[Mapping[str, Any]] | None,
    filename: str,
    metadata: Mapping[str, Any] | None = None,
    fieldnames: Iterable[str] | None = None,
) -> HttpResponse:
    """Serialize one finite list page and disclose any incomplete export."""

    page_rows = list(rows or ())
    derived_fieldnames = (key for row in page_rows for key in row)
    fieldnames = list(dict.fromkeys([*(fieldnames or ()), *derived_fieldnames]))
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([_format_csv_cell(field) for field in fieldnames])
    for row in page_rows:
        writer.writerow([_format_csv_cell(row.get(field)) for field in fieldnames])

    read_metadata = metadata or {}
    truncated = bool(
        read_metadata.get("has_more")
        or read_metadata.get("total_rows_is_lower_bound")
        or read_metadata.get("query_complete") is False
        or _legacy_total_exceeds_rows(read_metadata, len(page_rows))
    )
    inexact_candidates = bool(
        read_metadata.get("query_exact") is False
        or read_metadata.get("ordering_exact") is False
    )
    if truncated:
        marker = (
            f"# export truncated after {len(page_rows)} rows; "
            "refine filters to export a complete bounded page"
        )
        if inexact_candidates:
            marker += "; candidate membership or ordering is inexact"
        writer.writerow([marker])
    elif inexact_candidates:
        writer.writerow(
            [
                "# export candidate membership or ordering is inexact; "
                "results are not an exact ordered population"
            ]
        )

    response = HttpResponse(buffer.getvalue(), content_type="text/csv")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response
