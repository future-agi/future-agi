"""The text of an uploaded CSV file."""

import codecs

_BYTE_ORDER_MARKS = {
    codecs.BOM_UTF8: "utf-8",
    codecs.BOM_UTF16_LE: "utf-16-le",
    codecs.BOM_UTF16_BE: "utf-16-be",
}


class CsvTextError(ValueError):
    """The file cannot be read as text; the message is safe to show."""


def _is_damaged_utf8(data: bytes) -> bool:
    """Whether more characters of several bytes are right UTF-8 than places are wrong.

    In Windows-1252 two letters or signs in a row can look like UTF-8 by chance.
    """
    replacement = "\N{REPLACEMENT CHARACTER}"
    text = data.decode("utf-8", errors="replace")
    wrong = text.count(replacement) - data.count(replacement.encode())
    beyond_ascii = len(text) - len(text.encode("ascii", errors="ignore"))
    return beyond_ascii - wrong > wrong


def csv_text(data: bytes) -> str:
    """The text of ``data``, without its byte order mark.

    Read by its byte order mark, else as UTF-8, else as Windows-1252, in which Excel
    saves a CSV in western countries. A byte without a meaning there is an error and
    never replaced. ``csvText`` in frontend/src/sections/develop/AddDatasetDrawer/
    importFile.js reads the preview of the same file by the same rules.
    """
    mark = next((mark for mark in _BYTE_ORDER_MARKS if data.startswith(mark)), b"")
    if mark:
        data, encoding = data[len(mark) :], _BYTE_ORDER_MARKS[mark]
    else:
        try:
            return data.decode("utf-8")
        except UnicodeDecodeError:
            encoding = "utf-8" if _is_damaged_utf8(data) else "cp1252"
    try:
        return data.decode(encoding)
    except UnicodeDecodeError as exc:
        line = data[: exc.start].decode(encoding).count("\n") + 1
        raise CsvTextError(
            f"Line {line} of the file has a character that can't be read. Save the "
            'file again as UTF-8 (in Excel: "CSV UTF-8") and upload it again.'
        ) from exc
