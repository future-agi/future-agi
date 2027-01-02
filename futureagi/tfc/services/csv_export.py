"""Shared streaming CSV export service with bounded row caps and cell escaping."""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.http import StreamingHttpResponse

DEFAULT_MAX_EXPORT_ROWS = 10_000
_SPREADSHEET_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

# Whole texts that start with a spreadsheet prefix but cannot call a function or
# refer to another file or program. A spreadsheet may still calculate a few of
# them when it opens the file, such as +1-415-555-0100. The same four as
# PLAIN_TEXT_RES in frontend/src/sections/common/export/writers.js.
_PLAIN_TEXT_RE = re.compile(
    "|".join(
        (
            # One number: -0.5, +4915, 1e-3, -1,234.50, -5%; or only a sign, as
            # in a "-" that stands for an empty value.
            r" *(?:[-+]?(?:\d[\d,]*(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?%?|[-+])\s*",
            # A phone number: +1 (415) 555-0100.
            r"\+[0-9][0-9 ().-]*",
            # A name: @cf/meta/llama-3.1-8b, @support.
            r"@[A-Za-z0-9._/:-]+",
            # A list item or a remark, "- too long", without a character a
            # function call, an external link or an embedded formula needs.
            r"- [^(|!=]*",
        )
    ),
    re.ASCII,
)


@dataclass(frozen=True)
class ExportColumn:
    """One CSV column: output header label and a field name or extractor callable."""

    header: str
    source: str | Callable[[Any], Any]


def is_plain_csv_text(text: str) -> bool:
    """Whether ``text`` as a whole is a number, a phone number, an ``@`` name or a
    ``- `` list item: a text that cannot call a function or refer to another file
    or program, though a spreadsheet may calculate a few of them."""
    return _PLAIN_TEXT_RE.fullmatch(text) is not None


def wants_exact_csv_values(request: Any) -> bool:
    """Whether an export goes to a program: a request made with an API key.

    A program reads the values themselves, so its file holds them unchanged. A
    file downloaded in the web app may be opened in a spreadsheet, so its cells
    go through ``sanitize_csv_cell``.
    """
    return getattr(request, "org_api_key", None) is not None


def sanitize_csv_cell(value: Any) -> Any:
    """Neutralize string values starting with spreadsheet prefix characters while
    preserving numeric and boolean types and plain texts unchanged."""
    if value is None:
        return ""
    if isinstance(value, (bool, int, float, Decimal)):
        return value
    text = str(value)
    stripped = text.lstrip(" ")
    if (
        stripped
        and stripped[0] in _SPREADSHEET_PREFIXES
        and not is_plain_csv_text(text)
    ):
        return f"'{text}"
    return text


def sanitize_export_filename(filename: str, *, default: str = "export.csv") -> str:
    """Return a clean header-safe CSV filename without path or control characters."""
    cleaned = _SAFE_FILENAME_RE.sub("_", (filename or "").strip()).strip("._")
    if not cleaned:
        cleaned = default
    if not cleaned.lower().endswith(".csv"):
        cleaned = f"{cleaned}.csv"
    return cleaned


def _normalize_columns(
    columns: Sequence[ExportColumn | tuple[str, str | Callable[[Any], Any]] | str],
) -> list[ExportColumn]:
    normalized: list[ExportColumn] = []
    for col in columns:
        if isinstance(col, ExportColumn):
            normalized.append(col)
        elif isinstance(col, str):
            normalized.append(ExportColumn(header=col, source=col))
        else:
            header, source = col
            normalized.append(ExportColumn(header=header, source=source))
    return normalized


def _extract_cell(row: Any, source: str | Callable[[Any], Any]) -> Any:
    if callable(source):
        return source(row)
    if isinstance(row, Mapping):
        return row.get(source, "")
    return getattr(row, source, "")


class ExportService:
    """Reusable streaming CSV exporter with consistent row caps and cell escaping."""

    def __init__(
        self,
        *,
        max_rows: int = DEFAULT_MAX_EXPORT_ROWS,
        escape_cells: bool = True,
    ) -> None:
        self.max_rows = max(1, int(max_rows))
        self.escape_cells = escape_cells
        self.rows_written = 0
        self.truncated = False

    def stream_csv(
        self,
        rows: Iterable[Any],
        columns: Sequence[ExportColumn | tuple[str, str | Callable[[Any], Any]] | str],
    ) -> Iterator[str]:
        """Yield a CSV header line followed by up to ``self.max_rows`` rows."""
        specs = _normalize_columns(columns)
        self.rows_written = 0
        self.truncated = False

        buf = io.StringIO()
        writer = csv.writer(buf)

        writer.writerow([spec.header for spec in specs])
        yield buf.getvalue()
        buf.seek(0)
        buf.truncate()

        for row in rows:
            if self.rows_written >= self.max_rows:
                self.truncated = True
                break
            values = [_extract_cell(row, spec.source) for spec in specs]
            if self.escape_cells:
                values = [sanitize_csv_cell(v) for v in values]
            writer.writerow(values)
            self.rows_written += 1
            yield buf.getvalue()
            buf.seek(0)
            buf.truncate()

    def build_streaming_csv_response(
        self,
        rows: Iterable[Any],
        columns: Sequence[ExportColumn | tuple[str, str | Callable[[Any], Any]] | str],
        *,
        filename: str = "export.csv",
        content_type: str = "text/csv; charset=utf-8",
    ) -> StreamingHttpResponse:
        """Build a ``StreamingHttpResponse`` carrying standard CSV download headers."""
        safe_name = sanitize_export_filename(filename)
        response = StreamingHttpResponse(
            self.stream_csv(rows, columns),
            content_type=content_type,
        )
        response["Content-Disposition"] = f'attachment; filename="{safe_name}"'
        response["X-Export-Max-Rows"] = str(self.max_rows)
        return response
