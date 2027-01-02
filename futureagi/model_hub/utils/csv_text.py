"""The text and the rows of an uploaded CSV file.

The browser shows a file before it is uploaded, by the same rules: csvText.js in
frontend/src/sections/develop/AddDatasetDrawer. Change both together.
"""

import codecs
import csv
import re
from io import StringIO
from itertools import islice
from typing import Any

from model_hub.services.file_import_limits import MAX_IMPORT_ROWS

LINE_END = re.compile(r"\r\n|\r|\n")
_BYTE_ORDER_MARKS = {
    codecs.BOM_UTF8: "utf-8",
    codecs.BOM_UTF16_LE: "utf-16-le",
    codecs.BOM_UTF16_BE: "utf-16-be",
}
_REPLACEMENT = "\N{REPLACEMENT CHARACTER}"
# In this order where two stand in the header equally often, or none does.
_SEPARATORS = "\t;,|"
# A file without line breaks is all header. Names are far shorter.
MAX_HEADER_LENGTH = 1_000_000
_SAVE_AGAIN = (
    'Save the file again as UTF-8 (in Excel: "CSV UTF-8") and upload it again.'
)
_CORRECT = "Correct the file and upload it again; no rows will be imported."


class CsvTextError(ValueError):
    """The file cannot be read; the message is safe to show."""


def _line_after(before: str) -> int:
    return len(LINE_END.findall(before)) + 1


def _unreadable(before: str) -> CsvTextError:
    return CsvTextError(
        f"Line {_line_after(before)} of the file has a character that can't be read. "
        f"{_SAVE_AGAIN}"
    )


def _is_damaged_utf8(data: bytes) -> bool:
    """Whether ``data`` has at least as many whole characters of UTF-8 as broken ones.

    Only characters beyond ASCII count. One that was cut counts once.
    """
    text = data.decode("utf-8", errors="replace")
    broken = text.count(_REPLACEMENT) - data.count(_REPLACEMENT.encode())
    beyond_ascii = len(text) - len(text.encode("ascii", errors="ignore"))
    return beyond_ascii - broken >= broken


def csv_text(data: bytes) -> str:
    """The text of ``data``, without byte order marks in front.

    1. A byte order mark decides.
    2. What is valid UTF-8 is UTF-8.
    3. A damaged UTF-8 file is refused: nothing is replaced.
    4. Anything else is Windows-1252, in which Excel saves a CSV in western countries.
    """
    mark = next((mark for mark in _BYTE_ORDER_MARKS if data.startswith(mark)), b"")
    encoding = _BYTE_ORDER_MARKS.get(mark, "utf-8")
    try:
        text = data[len(mark) :].decode(encoding)
    except UnicodeDecodeError as exc:
        if mark or _is_damaged_utf8(data):
            raise _unreadable(exc.object[: exc.start].decode(encoding)) from exc
        text = data.decode("cp1252", errors="replace")
        # Five bytes have no meaning in Windows-1252.
        unknown = text.find(_REPLACEMENT)
        if unknown >= 0:
            raise _unreadable(text[:unknown]) from exc
    text = text.lstrip("\ufeff")
    nul = text.find("\x00")
    if nul >= 0:
        raise CsvTextError(
            f"Line {_line_after(text[:nul])} of the file has an empty (NUL) character, "
            f"as in a file in UTF-16 without a byte order mark. {_SAVE_AGAIN}"
        )
    return text


def _quote_end(text: str, start: int) -> int:
    """Where the quote that opens at ``start`` closes, or -1."""
    end = text.find('"', start + 1)
    while end >= 0 and text.startswith('"', end + 1):
        end = text.find('"', end + 2)
    return end


def _separator(text: str) -> str:
    """The separator that stands in the header most often, outside of quotes."""
    counts = dict.fromkeys(_SEPARATORS, 0)
    start = len(text) - len(text.lstrip("\r\n"))
    at, opens = start, True
    while at < len(text):
        if at - start > MAX_HEADER_LENGTH:
            raise CsvTextError(
                f"The first line has more than {MAX_HEADER_LENGTH:,} characters, so it "
                "can't hold the column names. Check the line breaks of the file and "
                "upload it again."
            )
        sign = text[at]
        if sign in "\r\n":
            break
        if sign == '"' and opens:
            at = _quote_end(text, at)
            if at < 0:
                break
            opens = False
        else:
            opens = sign in counts
            if opens:
                counts[sign] += 1
        at += 1
    return max(counts, key=counts.__getitem__)


def _open_quote_line(text: str, line: int, separator: str) -> int:
    """The line of the quote that is never closed, in the record that begins at ``line``."""
    at = 0
    if line > 1:
        # From the line end in front: a quote opens behind one, or behind a separator.
        at = next(islice(LINE_END.finditer(text), line - 2, None)).end() - 1
    opening = re.compile(f'(?:^|[{re.escape(separator)}\r\n])"')
    while found := opening.search(text, at):
        at = _quote_end(text, found.end() - 1) + 1
        if not at:
            return _line_after(text[: found.end() - 1])
    return line


def _rows(text: str) -> list[list[str]]:
    separator = _separator(text)
    # A cell can be as long as the file. The default refuses more than 128 KB.
    csv.field_size_limit(max(csv.field_size_limit(), len(text)))
    # newline="": a single CR ends a line too.
    reader = csv.reader(StringIO(text, newline=""), delimiter=separator, strict=True)
    rows: list[list[str]] = []
    line = 1
    try:
        for row in reader:
            if row:  # A blank line is no row.
                if len(rows) > MAX_IMPORT_ROWS:
                    raise CsvTextError(
                        f"File import exceeds {MAX_IMPORT_ROWS:,} rows. "
                        "Split the file into smaller imports."
                    )
                if rows and len(row) != len(rows[0]):
                    raise CsvTextError(
                        f"CSV rows have inconsistent column counts. {_CORRECT} "
                        f"Line {line}: Expected {len(rows[0])} values, found {len(row)}."
                    )
                rows.append(row)
            line = reader.line_num + 1
    except csv.Error as exc:
        if "unexpected end of data" in str(exc):
            line = _open_quote_line(text, line, separator)
            raise CsvTextError(
                f"The CSV has a quote that is never closed. {_CORRECT} "
                f"Line {line}: This quote is never closed."
            ) from exc
        raise CsvTextError(
            f"The CSV has text after a closing quote. {_CORRECT} "
            f"Line {reader.line_num}: Text after a closing quote."
        ) from exc
    return rows


def csv_rows(text: str) -> list[list[str]]:
    """The header and the rows of ``text``, each with as many values as the header.

    Curly quotes are read as text. Only where that gives no table are they read as the
    quotes around a cell.
    """
    try:
        rows = _rows(text)
    except CsvTextError as problem:
        straight = re.sub("[“”„‟]", '"', text)
        if straight == text:
            raise
        try:
            rows = _rows(straight)
        except CsvTextError:
            raise problem from None
    if not rows:
        raise CsvTextError("The file contains no data")
    if len(rows) == 1:
        raise CsvTextError("The file contains only a header row with no data.")
    return rows


def csv_file_rows(file_obj: Any) -> list[list[str]]:
    """The header and the rows of an uploaded file, as csv_text and csv_rows read it."""
    file_obj.seek(0)
    raw = file_obj.read()
    return csv_rows(csv_text(raw.encode() if isinstance(raw, str) else raw))
