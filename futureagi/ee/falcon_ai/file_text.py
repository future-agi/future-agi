"""What the model is shown of an attached file, and what it is told about the rest.

A file is shown from its beginning. Cut without a word, it gave wrong totals with full
confidence: the model took the part for the whole file. So a part always says how much
of the file it is, and the run says which files are parts (``cut_files_note``).
"""

from __future__ import annotations

import codecs
import csv
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

# Characters of one file in the message of a turn.
SHOWN_CHARS = 20_000
# Characters of a file that are kept to be read on in.
MAX_KEPT_CHARS = 1_000_000
# Until January 2027 this much was kept, without a word about the rest.
_KEPT_BEFORE = 50_000
_MAX_NAME_CHARS = 60
_BYTE_ORDER_MARKS = {
    codecs.BOM_UTF8: "utf-8",
    codecs.BOM_UTF16_LE: "utf-16-le",
    codecs.BOM_UTF16_BE: "utf-16-be",
}

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

_NOTE = re.compile(r"\n\n\[Only a part of this file was kept\. ([^\n]*)\]\Z")
_SHEET = re.compile(r"(?:\A|\n\n)## Sheet: ([^\n]*)(?:\n|\Z)")
# As ``io.StringIO(text, newline="")`` splits them, but one at a time.
_LINE = re.compile(r"[^\r\n]*(?:\r\n?|\n)|[^\r\n]+")

# The last line of every workbook that is not cut, since January 2027. Of another file
# only when there is something to say about it.
_WHOLE = re.compile(r"\n\n\[This (?:workbook|file) was kept whole\.(?: ([^\n]*))?\]\Z")
# An empty sheet left no heading then, so a workbook of more than 20 sheets with an
# empty one among the first 20 is not recognised as cut.
_ROWS_BEFORE, _ROWS_IN_ALL_BEFORE, _SHEETS_BEFORE = 200, 1_000, 20
_PERHAPS_CUT = (
    f"When this workbook was uploaded, at most {_ROWS_BEFORE} rows of a sheet, "
    f"{_ROWS_IN_ALL_BEFORE:,} rows in all and {_SHEETS_BEFORE} sheets were kept. Whether "
    "it has more than is shown here is not known. To be sure, the user can attach it "
    "again."
)


@dataclass(frozen=True)
class CutFile:
    """A file of which the message shows a part."""

    number: int  # the name it has in the message
    text: str  # what is kept of it
    goes_on: tuple[tuple[str, int], ...]  # which part of the text, and from where
    all_kept: bool
    perhaps_whole: bool = False  # nobody knows whether there is more of it


# ── What is kept of an upload ──


def with_note(text: str, note: str) -> str:
    """``text`` with a last line that says what of the file is not in it."""
    one_line = " ".join(note.split())
    return f"{text}\n\n[Only a part of this file was kept. {one_line}]"


def whole_workbook(text: str, remark: str = "") -> str:
    about = " ".join(["This workbook was kept whole.", remark]).rstrip()
    return f"{text}\n\n[{about}]"


def with_remark(stored: str, remark: str) -> str:
    """``stored`` with something to know about the file, whether it is whole or not."""
    if found := _NOTE.search(stored, max(0, len(stored) - 5_000)):
        return with_note(stored[: found.start()], f"{found[1]} {remark}")
    return f"{stored}\n\n[This file was kept whole. {remark}]"


def _is_damaged_utf8(data: bytes) -> bool:
    """Whether more signs of several bytes are right UTF-8 than places are wrong. What
    is left of a sign that was cut off is one place."""
    bad = "\N{REPLACEMENT CHARACTER}"
    text = data.decode("utf-8", errors="replace")
    wrong = text.count(bad) - data.count(bad.encode())
    return len(re.findall(r"[^\x00-\x7f]", text)) - wrong > wrong


def read_text(data: bytes) -> tuple[str, bool]:
    """The text of a file, and whether every byte of it had a meaning.

    By its byte order mark, else as UTF-8, also when a few bytes of it are damaged, else
    as Windows-1252, in which Excel saves a CSV in western countries.
    """
    mark = next((mark for mark in _BYTE_ORDER_MARKS if data.startswith(mark)), b"")
    if mark:
        data, encoding = data[len(mark) :], _BYTE_ORDER_MARKS[mark]
    else:
        try:
            return data.decode("utf-8"), True
        except UnicodeDecodeError:
            encoding = "utf-8" if _is_damaged_utf8(data) else "cp1252"
    try:
        return data.decode(encoding), True
    except UnicodeDecodeError:
        return data.decode(encoding, errors="replace"), False


def _perhaps_cut_before(text: str) -> bool:
    """Whether a workbook without a word about it fills a limit of before."""
    parts = _parts(text, XLSX_TYPE)
    # A line break in a cell makes lines that are no rows, so these are at most more.
    lines = [text.count("\n", part.start, part.end) + 1 for part in parts]
    return (
        max(lines) >= _ROWS_BEFORE
        or sum(lines) >= _ROWS_IN_ALL_BEFORE
        or len(parts) >= _SHEETS_BEFORE
    )


def split_note(stored: str, content_type: str = "") -> tuple[str, str]:
    """The kept text, and what it says about the rest of the file."""
    if found := _WHOLE.search(stored, max(0, len(stored) - 5_000)):
        return stored[: found.start()], ""
    if found := _NOTE.search(stored, max(0, len(stored) - 5_000)):
        return stored[: found.start()], found[1]
    if len(stored) == _KEPT_BEFORE:
        return stored, (
            f"Only its first {_KEPT_BEFORE:,} characters were kept, and how much "
            "follows is not known."
        )
    if (
        content_type == XLSX_TYPE
        and len(stored) < _KEPT_BEFORE
        and _perhaps_cut_before(stored)
    ):
        return stored, _PERHAPS_CUT
    return stored, ""


def keep_text(text: str, max_chars: int, *, table: bool) -> str:
    """What is kept of a text file: all of it, or its beginning and how long it is."""
    if len(text) <= max_chars:
        return text
    stop, _, total = _beginning(text, 0, len(text), max_chars, table)
    rows = f" and {total:,} rows below line 1" if table and total else ""
    return with_note(
        text[:stop],
        f"The file has {len(text):,} characters{rows}. Its first {stop:,} characters "
        "were kept.",
    )


def sheet_name(name: str) -> str:
    return " ".join(str(name).split())[:_MAX_NAME_CHARS]


# ── What is shown of it ──


def _reads_as_table(
    text: str, start: int, end: int, delimiter: str, *, ragged: bool
) -> bool:
    """Whether every quote opens or closes a cell of a table with this delimiter.

    And, unless it may be ``ragged``, whether the records that go over several lines
    have a width that others have: a quote that is missing somewhere makes one long
    record of some others. The heading can be wider, or a title.
    """
    start += text.startswith("\ufeff", start)
    lines_read = quotes = 0

    def lines():
        nonlocal lines_read, quotes
        for line in _LINE.finditer(text, start, end):
            lines_read += 1
            quotes += line.group().count('"')
            yield line.group()

    records = read = 0
    in_one_line: set[int] = set()
    over_lines: set[int] = set()
    try:
        for record in csv.reader(lines(), delimiter=delimiter, strict=True):
            if quotes % 2:  # It took a quote for a sign of the text.
                return False
            if record and records:
                widths = over_lines if lines_read - read > 1 else in_one_line
                widths.add(len(record))
            records += bool(record)
            read = lines_read
    except csv.Error:
        return False
    return ragged or over_lines <= in_one_line or len(in_one_line | over_lines) == 1


def _count_rows(
    text: str, start: int, end: int, stop: int, *, ours: bool = False
) -> tuple[int, int, int] | None:
    """How many records of a table end up to ``stop``, where the last of them ends, and
    how many there are up to ``end``. None if that is not sure.

    A line break is inside a cell when an odd number of quotes stands before it, with
    any delimiter. A 10 MB file can have five million rows, so they are counted and
    never listed. ``ours``: a sheet as ``views.py`` writes it, with commas and with rows
    of any length.
    """
    if start >= end:
        return 0, start, 0
    if (
        text[start] != "\n"
        and text.find('"', start, end) < 0
        and text.find("\r", start, end) < 0
        and text.find("\n\n", start, end) < 0
    ):
        # Every line is a record, as in most tables.
        rows = text.count("\n", start, end) + (text[end - 1] != "\n")
        if stop >= end:
            return rows, end, rows
        last = max(start, text.rfind("\n", start, stop) + 1)
        return text.count("\n", start, last), last, rows

    within, last, rows = 0, start, 0
    is_open, is_blank, over_lines = False, True, False
    for found in _LINE.finditer(text, start, end):
        line = found.group()
        is_blank = is_blank and not line.strip("\r\n")
        if line.count('"') % 2:
            is_open = not is_open
        if is_open:
            over_lines = True
            continue
        if not is_blank:
            rows += 1
            if found.end() <= stop:
                within, last = rows, found.end()
        is_blank = True
    if is_open:
        return None
    if over_lines and not any(
        _reads_as_table(text, start, end, delimiter, ragged=ours)
        for delimiter in ("," if ours else ",;\t|")
    ):
        return None
    return within, last, rows


def _beginning(
    text: str, start: int, end: int, room: int, table: bool, *, ours: bool = False
) -> tuple[int, int, int]:
    """Where the beginning that fits ``room`` stops, and in a table how many rows below
    its first line it has, of how many, 0 if that is not sure. It ends with a whole row
    or, if it can, line."""
    stop = min(end, start + room)
    if table and (counted := _count_rows(text, start, end, stop, ours=ours)):
        whole, last, rows = counted
        if whole > 1 or stop == end:
            return last if stop < end else end, max(0, whole - 1), max(0, rows - 1)
    if stop < end:
        line = text.rfind("\n", start, stop) + 1
        if line - start > (stop - start) * 3 // 4:
            stop = line
    return stop, 0, 0


def _shares(sizes: Sequence[int], room: int) -> list[int]:
    """``room`` for parts of these sizes: what a small one leaves, the others get."""
    shares = [0] * len(sizes)
    for left, at in zip(
        range(len(sizes), 0, -1),
        sorted(range(len(sizes)), key=sizes.__getitem__),
        strict=True,
    ):
        shares[at] = min(sizes[at], room // left)
        room -= shares[at]
    return shares


@dataclass(frozen=True)
class _Part:
    name: str  # as the text about the file calls it
    title: str  # the same with the customer's name for it
    top: int  # where its heading begins
    start: int
    end: int


def _parts(text: str, content_type: str) -> list[_Part]:
    """The file, or each sheet of a workbook."""
    sheets = list(_SHEET.finditer(text)) if content_type == XLSX_TYPE else []
    if not sheets:
        return [_Part("", "", 0, 0, len(text))]
    ends = [sheet.start() for sheet in sheets[1:]] + [len(text)]
    return [
        _Part(
            f"sheet {number}",
            f"sheet {number} ({sheet_name(sheet[1])})",
            sheet.start(),
            min(sheet.end(), end),
            end,
        )
        for number, (sheet, end) in enumerate(zip(sheets, ends, strict=True), 1)
    ]


def show_file(
    label: str,
    name: str,
    content_type: str,
    size: int,
    stored: str,
    *,
    number: int,
    chars: int | None = None,
) -> tuple[str, CutFile | None]:
    """The text of a file for the message. ``number`` is its name if it is cut.

    ``chars``: how long the kept text is, when ``stored`` is only its beginning.
    """
    about = f"{label}: {name} ({content_type}, {size} bytes)"
    readable = chars is None or chars <= len(stored)
    text, note = split_note(stored, content_type)
    whole = _WHOLE.search(stored, max(0, len(stored) - 5_000))
    remark = (whole and whole[1]) or ""
    if not readable:
        text, note = (
            stored,
            f"These are the first of the {chars:,} characters that were kept.",
        )
    if len(text) <= SHOWN_CHARS and not note:
        about += f". {remark}" if remark else ""
        return f"[{about}]\n```\n{text}\n```", None
    ours = content_type == XLSX_TYPE
    table = ours or content_type == "text/csv" or name.lower().endswith(".csv")
    if ours and readable and text == stored:
        # Of before January 2027: a cell with a line break was not quoted.
        table = False
    parts = _parts(text, content_type)
    shares = _shares([part.end - part.start for part in parts], SHOWN_CHARS)
    shown, said, goes_on = [], [], []
    for part, room in zip(parts, shares, strict=True):
        stop, rows, all_rows = _beginning(
            text, part.start, part.end, room, table, ours=ours
        )
        shown.append(text[part.top : stop].rstrip("\n"))
        if stop == part.end:
            if part.name:
                said.append(
                    f"{part.title}{': all that was kept' if note else ' whole'}"
                )
            continue
        goes_on.append((part.name, stop))
        # Of a file that was not kept whole, only its note knows how long it is.
        if all_rows:
            of = "" if note else f" of the {all_rows:,}"
            words = f"line 1 and the first {rows:,}{of} rows below it"
        else:
            of = "" if note else f" of {part.end - part.start:,}"
            words = f"characters 1 to {stop - part.start:,}{of}"
        said.append(f"{part.title}: {words}" if part.name else words)
    perhaps_whole = note == _PERHAPS_CUT and not goes_on
    words = "; ".join(said)
    head = f"[{about}. CUT FILE {number}, "
    head += "PERHAPS SHOWN IN PART" if perhaps_whole else "SHOWN IN PART"
    head += f": {words}." if words else "."
    head += f" {note or remark}]" if note or remark else "]"
    body = "".join(shown)
    end = (
        "may go on. That is not known."
        if perhaps_whole
        else "goes on. The rest is not shown here."
    )
    block = f"{head}\n```\n{body}\n```\n[CUT FILE {number} {end}]"
    kept = f"{text}\n\n[{note or remark}]" if note or remark else text
    return block, CutFile(
        number,
        kept,
        tuple(goes_on) if readable else (),
        all_kept=not note,
        perhaps_whole=perhaps_whole,
    )


def cut_files_note(
    files: Sequence[CutFile], handles: Mapping[int, str] | None = None
) -> str:
    """What the model is told outside the file block, so without any text of a file.

    ``handles``: where a run with ``read_result`` keeps the texts, by file number.
    """
    handles = handles or {}
    lines = [
        "You see the files marked CUT FILE above only in part. A count, a sum, an "
        "average, a highest value or 'it is not in the file' that comes from a part is "
        "wrong for the file."
    ]
    for file in files:
        line = f"- CUT FILE {file.number}: "
        if file.perhaps_whole:
            lines.append(
                f"{line}this may be all of it or only its beginning, nobody knows. Give "
                "a figure for what you see, and say that the file may have more."
            )
            continue
        handle = handles.get(file.number)
        if handle is None or not file.goes_on:
            lines.append(f"{line}the rest cannot be read here.")
            continue
        places = [
            f'{f"{name}: " if name else ""}read_result(handle="{handle}", offset={at})'
            for name, at in file.goes_on
        ]
        line += f"read on where it stops with {', '.join(places)}. "
        line += f'read_result(handle="{handle}", contains="...") finds a text in it.'
        if not file.all_kept:
            line += " What lies behind the end of this text cannot be read here."
        lines.append(line)
    if any(file.number in handles and file.goes_on for file in files):
        lines.append(
            "Before you count, add up, compare or say that something is missing, read "
            "the rest to its end."
        )
    lines.append(
        "If you have not read a file to its end, say how much of it you read, give such "
        "a figure for that part only, and say that the one for the whole file is not "
        "known. Call a file by its own name when you answer."
    )
    return "\n".join(lines)


def keep_files(
    files: Sequence[CutFile], hold: Callable[[str, str], str]
) -> dict[int, str]:
    """Put the texts that go on behind handles of this run, by file number."""
    return {
        file.number: hold(f"CUT FILE {file.number}", file.text)
        for file in files
        if file.goes_on
    }
