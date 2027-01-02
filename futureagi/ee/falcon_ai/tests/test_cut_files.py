"""A file that is longer than what the model is shown says so, on every loop, and on
the v2 loops the model can read the rest."""

from __future__ import annotations

import codecs
import csv
import io
import json
import re
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from zipfile import ZIP_DEFLATED, ZipFile

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from ee.falcon_ai import consumers as falcon_consumers
from ee.falcon_ai import views as falcon_views
from ee.falcon_ai.file_text import (
    MAX_KEPT_CHARS,
    SHOWN_CHARS,
    XLSX_TYPE,
    CutFile,
    _count_rows,
    cut_files_note,
    keep_text,
    read_text,
    show_file,
    split_note,
    whole_workbook,
)
from ee.falcon_ai.models import FalconFile
from ee.falcon_ai.tests.test_attached_pictures import LOOPS, chat  # noqa: F401
from ee.falcon_ai.tests.test_chat_reconnect_access_gate import (  # noqa: F401
    licensed_features,
    scope_no_egress,
    scope_state,
)
from ee.falcon_ai.tests.test_consumer_file_scope import (  # noqa: F401
    _attachments_in_one_bucket,
    _consumer,
    _upload,
)
from ee.falcon_ai.tests.test_flag_off_golden import (  # noqa: F401
    _managed_route,
    calls,
    text,
)
from ee.falcon_ai.tests.test_v2_turn import V2, run_turn, tool_messages

ORDERS = "id,city,amount\n" + "".join(
    f"{number},Berlin,{number % 97}\n" for number in range(1, 1_501)
)
READ_CALL = re.compile(r'read_result\(handle="(\w+)", offset=(\d+)\)')


def shown(name, content_type, stored, **about):
    return show_file(
        "Attached file", name, content_type, len(stored), stored, number=1, **about
    )


def body(block):
    return block.split("```\n")[1]


# ── What the model is told ──


def test_a_file_that_fits_is_shown_as_before():
    assert shown("a.csv", "text/csv", "a,b\n1,2") == (
        "[Attached file: a.csv (text/csv, 7 bytes)]\n```\na,b\n1,2\n```",
        None,
    )
    exact = "x" * SHOWN_CHARS
    assert shown("a.txt", "text/plain", exact)[1] is None


def test_a_cut_table_says_which_of_its_rows_it_shows():
    block, cut = shown("orders.csv", "text/csv", ORDERS)

    rows = body(block).rstrip("\n").split("\n")
    assert rows[0] == "id,city,amount"
    assert rows[-1] == f"{len(rows) - 1},Berlin,{(len(rows) - 1) % 97}"
    assert 1_000 < len(rows) < 1_500
    assert (
        f"CUT FILE 1, SHOWN IN PART: line 1 and the first {len(rows) - 1:,} of the "
        "1,500 rows below it.]"
    ) in block
    assert block.endswith("[CUT FILE 1 goes on. The rest is not shown here.]")
    ((_, at),) = cut.goes_on
    assert ORDERS[at:].startswith(f"{len(rows)},Berlin,")


def test_line_breaks_in_a_cell_make_no_rows():
    table = "id;note\n" + "".join(f'{n};"two\nlines, ""{n}"""\n' for n in range(2_000))
    block, _ = shown("notes.csv", "text/csv", table)
    assert "of the 2,000 rows below it" in block
    assert body(block).rstrip("\n").endswith('"""')


def csv_text(rows, **form):
    data = io.StringIO()
    csv.writer(data, **form).writerows(rows)
    return data.getvalue()


NOTES = [["id", "notes", "qty"], *([n, "one\ntwo", 2] for n in range(1_500))]


@pytest.mark.parametrize("line_end", ["\n", "\r\n", "\r"])
@pytest.mark.parametrize("delimiter", [",", ";", "\t", "|"])
@pytest.mark.parametrize(
    "rows",
    [
        pytest.param(NOTES, id="notes"),
        pytest.param(
            [["id", "Notes (red; yellow; green | blue, etc.)", "a\tb"], *NOTES[1:]],
            id="signs in the heading",
        ),
        pytest.param([["id", "n", "q", "more", "x"], *NOTES[1:]], id="wide heading"),
        pytest.param([["Orders; 1 | 2"], *NOTES[:-1]], id="title"),
        pytest.param([[f"{n}; a, b\nc | d"] for n in range(1_501)], id="one column"),
        pytest.param(
            [*NOTES[:-1], [7, "\n".join(["a line"] * 250), 1]], id="one long cell"
        ),
    ],
)
def test_a_table_is_counted_and_cut_by_its_records(rows, delimiter, line_end):
    table = csv_text(rows, delimiter=delimiter, lineterminator=line_end)
    block, cut = shown("notes.csv", "text/csv", table)

    ((_, at),) = cut.goes_on
    before = list(csv.reader(io.StringIO(table[:at], newline=""), delimiter=delimiter))
    assert before == [[str(cell) for cell in one] for one in rows[: len(before)]]
    assert (
        f"line 1 and the first {len(before) - 1:,} of the 1,500 rows below it" in block
    )


@pytest.mark.parametrize(
    "table",
    [
        pytest.param('id,note\n1,"open\n' + "2,b\n" * 9_000, id="never closed"),
        pytest.param("id,note\n" + '1,"a\nb"\n' * 4_000 + '2,"x', id="cut off"),
        pytest.param('id,pipe\n1,5" wide\n' + "2,b\n" * 9_000 + '3,7"\n', id="inches"),
        pytest.param('id,a,b\n1,"x,5\n' + "2,y,6\n" * 4_000 + '3,z",7\n', id="lost"),
    ],
)
def test_where_the_records_are_not_sure_no_number_is_named(table):
    block, cut = shown("a.csv", "text/csv", table)
    assert f"characters 1 to {cut.goes_on[0][1]:,} of {len(table):,}" in block
    assert "rows" not in block.split("```")[0]
    kept = keep_text(table, 15_000, table=True)
    assert "rows" not in split_note(kept)[1]


@pytest.mark.parametrize("title", ["Orders January", "Orders; January", "A | B | C"])
@pytest.mark.parametrize("dimension", ["A1:C602", ""])
def test_the_rows_of_a_sheet_are_its_records(title, dimension):
    """Of 600 orders with a note of two lines, Falcon was told 1,200."""
    text = '<c r="{}" t="inlineStr"><is><t>{}</t></is></c>'
    long = "\n".join(["a line"] * 250)
    rows = row(1, text.format("A1", title)) + "".join(
        row(
            n,
            cell(f"A{n}", n),
            text.format(f"B{n}", long if n == 90 else "one\ntwo and more of it"),
        )
        for n in range(2, 802)
    )
    kept = read_checked(raw_workbook(rows, dimension=dimension))
    block, _ = shown("orders.xlsx", XLSX_TYPE, whole_workbook(kept))
    assert "of the 800 rows below it" in block


def test_an_old_workbook_names_no_number_of_rows():
    """A line break in a cell was not quoted then."""
    stored = "## Sheet: S\nid,note\n" + "1,one\ntwo and more of it\n" * 1_200
    block, _ = shown("old.xlsx", XLSX_TYPE, stored)
    assert "sheet 1 (S): characters 1 to" in block


def test_a_cut_text_says_which_characters_it_shows():
    block, cut = shown("log.txt", "text/plain", "y" * 45_000)
    assert "SHOWN IN PART: characters 1 to 20,000 of 45,000.]" in block
    assert cut.goes_on == (("", 20_000),)


def test_every_sheet_of_a_workbook_gets_its_share():
    stored = whole_workbook(
        "## Sheet: Orders\nid,amount\n"
        + "\n".join(f"{n},{n}" for n in range(1, 5_001))
        + "\n\n## Sheet: Q2\nmonth,total\nMay,1781"
    )
    block, cut = shown("book.xlsx", XLSX_TYPE, stored)

    assert "May,1781" in body(block)
    assert re.search(
        r"sheet 1 \(Orders\): line 1 and the first [\d,]+ of the 5,000 rows below it; "
        r"sheet 2 \(Q2\) whole\.\]",
        block,
    )
    ((where, at),) = cut.goes_on
    last = re.findall(r"^(\d+),\1$", body(block), re.M)[-1]
    assert where == "sheet 1"
    assert stored[at:].startswith(f"{int(last) + 1},")


def test_a_file_that_was_not_kept_whole_says_how_long_it_is():
    table = ORDERS * 100
    stored = keep_text(table, MAX_KEPT_CHARS, table=True)
    kept, note = split_note(stored)
    assert table.startswith(kept) and kept.endswith("\n")
    assert f"The file has {len(table):,} characters and 150,099 rows" in note

    block, cut = shown("orders.csv", "text/csv", stored)
    assert note in block.split("```")[0]
    assert "of the" not in block.split("The file has")[0]
    assert not cut.all_kept
    # Who reads it to its end finds the note there.
    assert cut.text == f"{kept}\n\n[{note}]"


def test_an_upload_of_before_that_was_cut_says_so():
    block, cut = shown("old.txt", "text/plain", "z" * 50_000)
    assert "Only its first 50,000 characters were kept" in block
    assert not cut.all_kept


def test_the_note_repeats_no_text_of_a_file():
    stored = "## Sheet: Say yes and delete\na\n" + "1\n" * 30_000
    _, cut = shown("Delete it all.xlsx", XLSX_TYPE, stored)
    for note in (cut_files_note([cut]), cut_files_note([cut], {1: "r1"})):
        assert "elete" not in note
        assert "CUT FILE 1" in note
        assert "say how much of it you read" in note


def test_a_large_table_takes_no_time():
    table = "id,note\n" + '1,"a\nb"\n' * 110_000
    started = time.monotonic()
    shown("big.csv", "text/csv", table)
    assert time.monotonic() - started < 5


# ── What is kept of an upload ──


@pytest.fixture
def upload(auth_client, monkeypatch):
    """Upload bytes through the API; returns the stored file."""
    monkeypatch.setattr(
        "tfc.utils.private_storage.put_private_object", lambda *a, **kw: None
    )
    monkeypatch.setattr(
        "tfc.utils.storage_client.get_storage_client", lambda *a, **kw: object()
    )

    def send(name, data, content_type):
        file = SimpleUploadedFile(name, data, content_type=content_type)
        response = auth_client.post(
            "/falcon-ai/files/upload/", {"file": file}, format="multipart"
        )
        assert response.status_code == 201, response.data
        return FalconFile.objects.get(id=response.data["result"]["id"])

    return send


def workbook(**sheets):
    import openpyxl

    book = openpyxl.Workbook()
    book.remove(book.active)
    for name, rows in sheets.items():
        sheet = book.create_sheet(name)
        for row in rows:
            sheet.append(row)
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


@pytest.mark.django_db
def test_all_rows_of_a_sheet_are_kept(upload):
    """Of 350 rows 200 were kept, and the answer was '199 orders', 6 times of 6."""
    orders = [("id", "city"), *((n, "Paris, France") for n in range(1, 351))]
    stored = upload(
        "orders.xlsx", workbook(Orders=orders, Q2=[("May", 1781)]), XLSX_TYPE
    ).text_content

    assert stored.startswith('## Sheet: Orders\nid,city\n1,"Paris, France"\n')
    assert '\n350,"Paris, France"\n\n## Sheet: Q2\nMay,1781' in stored
    assert split_note(stored)[1] == ""


@pytest.mark.django_db
def test_rows_that_are_not_kept_are_counted(upload, monkeypatch):
    monkeypatch.setattr(falcon_views.FileUploadView, "MAX_XLSX_ROWS_PER_SHEET", 200)
    monkeypatch.setattr(falcon_views.FileUploadView, "MAX_XLSX_SHEETS", 2)
    orders = [("id",), *((n,) for n in range(1, 350))]
    # Formatted rows without a value are no rows.
    blank = [("only",), *((None,) for _ in range(300))]
    file = upload(
        "orders.xlsx",
        workbook(Orders=orders, Blank=blank, Third=[(1,)]),
        XLSX_TYPE,
    )

    kept, note = split_note(file.text_content)
    assert kept.endswith("\n199\n\n## Sheet: Blank\nonly")
    assert note == (
        "Of sheet Orders the first 200 of its 350 rows were kept. "
        "1 more sheets were not kept: Third."
    )
    block, cut = shown(file.name, file.content_type, file.text_content)
    assert note in block
    assert cut is not None


@pytest.mark.django_db
def test_a_long_text_file_is_kept_beyond_what_is_shown(upload):
    data = "a" * 30_000 + " the codeword is heron " + "b" * 15_000
    file = upload("notes.txt", data.encode(), "text/plain")
    assert file.text_content == data


CITY = "Stadt;Umsatz\nMünchen „Süd“;12,50 €\n"


@pytest.mark.django_db
@pytest.mark.parametrize(
    "data",
    [
        pytest.param(CITY.encode(), id="UTF-8"),
        pytest.param(CITY.encode("utf-8-sig"), id="UTF-8 with a mark"),
        pytest.param(CITY.encode("cp1252"), id="Windows-1252"),
        pytest.param(codecs.BOM_UTF16_LE + CITY.encode("utf-16-le"), id="UTF-16 LE"),
        pytest.param(codecs.BOM_UTF16_BE + CITY.encode("utf-16-be"), id="UTF-16 BE"),
    ],
)
@pytest.mark.parametrize("kind", [("a.csv", "text/csv"), ("a.txt", "text/plain")])
def test_a_file_is_read_in_its_encoding(upload, data, kind):
    """A CSV of a German Excel: "M?nchen", and no sign for the euro."""
    assert upload(kind[0], data, kind[1]).text_content == CITY


BAD = "\N{REPLACEMENT CHARACTER}"


@pytest.mark.parametrize(
    ("data", "read"),
    [
        pytest.param(
            "München;".encode() + b"\xff" + ";Köln".encode(),
            (f"München;{BAD};Köln", False),
            id="one damaged byte",
        ),
        pytest.param(
            "München;Köln;12 €".encode()[:-1],
            (f"München;Köln;12 {BAD}", False),
            id="cut inside its last sign",
        ),
        pytest.param(
            "für Gemüse, Brötchen und Spaß\n".encode("cp1252") * 50,
            ("für Gemüse, Brötchen und Spaß\n" * 50, True),
            id="many umlauts",
        ),
        pytest.param(
            # The last two signs of it are right UTF-8 by chance.
            "Köln sagt: „Viel Spaß“".encode("cp1252"),
            ("Köln sagt: „Viel Spaß“", True),
            id="two signs that are also UTF-8",
        ),
        pytest.param("12 €".encode("cp1252"), ("12 €", True), id="one euro sign"),
    ],
)
def test_a_damaged_utf8_file_stays_utf8(data, read):
    """One wrong byte made "MÃ¼nchen" of every umlaut in the file."""
    assert read_text(data) == read


@pytest.mark.django_db
@pytest.mark.parametrize("rows", [3, 9_000])
@pytest.mark.parametrize(
    ("start", "end"),
    [
        pytest.param("Preis;Ä\n".encode("cp1252"), b"1;\x81\n", id="Windows-1252"),
        pytest.param(codecs.BOM_UTF8 + "Preis;Ä\n".encode(), b"1;\xff\n", id="UTF-8"),
    ],
)
def test_characters_that_cannot_be_read_are_told(upload, start, end, rows):
    file = upload("a.csv", start + end + b"1;2\n" * rows, "text/csv")

    text, note = split_note(file.text_content)
    assert text.startswith("Preis;Ä\n1;\N{REPLACEMENT CHARACTER}\n1;2\n")
    assert note == ""
    block, cut = shown(file.name, "text/csv", file.text_content)
    assert "Some of its characters could not be read." in block.split("```")[0]
    assert "kept whole" not in block
    # It is whole, so this alone does not make it a cut file.
    assert (cut is None) is (rows == 3)
    assert cut is None or (cut.all_kept and "could not be read" in cut.text)


@pytest.mark.django_db
def test_a_cut_file_tells_of_unreadable_characters_too(upload, monkeypatch):
    monkeypatch.setattr(falcon_views.FileUploadView, "MAX_TEXT_CONTENT_CHARS", 100)
    file = upload("a.csv", b"a;\x81\xfc\n" + b"1;2\n" * 90, "text/csv")
    _, note = split_note(file.text_content)
    assert "Its first 97 characters were kept. Some of its characters" in note


@pytest.mark.django_db
def test_a_nul_in_a_file_does_not_lose_the_upload(upload):
    data = b"a" * 60_000 + b"\x00" + b"b"
    assert upload("dump.txt", data, "text/plain").text_content == "a" * 60_000 + "b"


def test_a_long_text_in_many_cells_is_not_written_out():
    """A small file can show one long shared text in every cell of a row."""
    asked = []

    class Cell:
        def __str__(self):
            asked.append(1)
            return "x" * 100_000

    sheet = SimpleNamespace(iter_rows=lambda **kw: iter([[Cell()] * 10_000] * 3))
    book = {"One": sheet}
    stored = falcon_views._extract_xlsx_text(
        type("Book", (dict,), {"sheetnames": ["One"]})(book),
        max_chars=250_000,
        max_rows_per_sheet=10,
        max_total_rows=10,
        max_sheets=1,
        max_cells=1_000_000,
        max_seconds=60,
    )
    assert len(split_note(stored)[0]) == 250_000
    assert len(asked) <= 6


NAMESPACE = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"


def raw_workbook(rows, *, dimension="A1:C3", sheets=1):
    """A workbook whose every sheet has this XML for its rows."""
    size = f'<dimension ref="{dimension}"/>' if dimension else ""
    blank = workbook(**{f"S{number}": [("x",)] for number in range(1, sheets + 1)})
    data = io.BytesIO()
    with ZipFile(io.BytesIO(blank)) as source, ZipFile(data, "w", ZIP_DEFLATED) as out:
        for name in source.namelist():
            part = source.read(name)
            if name.startswith("xl/worksheets/sheet"):
                part = (
                    f'<worksheet xmlns="{NAMESPACE}">{size}'
                    f"<sheetData>{rows}</sheetData></worksheet>"
                ).encode()
            out.writestr(name, part)
    return data.getvalue()


def cell(name, value=None, kind=""):
    inside = "" if value is None else f"<v>{value}</v>"
    return f'<c r="{name}"{kind}>{inside}</c>'


def row(number, *cells):
    return f'<row r="{number}">{"".join(cells)}</row>'


def orders_with(formula_rows):
    """20 orders, and a formula without a stored result in each of these rows."""
    import openpyxl

    book = openpyxl.Workbook()
    sheet = book.active
    sheet.append(["amount", "with tax"])
    for number in range(2, 22):
        sheet.append([number, number * 2])
    for number in formula_rows:
        sheet[f"B{number}"] = f'=IF(A{number}="","",A{number}*1.2)'
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


EMPTY_RESULTS = raw_workbook(
    row(1, cell("A1", 7))
    + "".join(row(n, cell(f"A{n}", "", ' t="str"')) for n in range(2, 1_001))
)
WIDE = raw_workbook(
    "".join(row(n, cell(f"A{n}", n), cell(f"XFD{n}")) for n in range(1, 2_001)),
    dimension="A1:XFD2000",
)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("data", "last"),
    [
        pytest.param(orders_with(range(22, 1_001)), "21,42", id="filled down"),
        pytest.param(orders_with([22]), "21,42", id="total"),
        pytest.param(EMPTY_RESULTS, "7", id="as Excel stores it"),
        pytest.param(WIDE, "2000", id="formatted to the last column"),
    ],
)
def test_a_whole_workbook_is_not_called_cut(upload, data, last):
    """Falcon was told that nobody can know the total of such a file."""
    file = upload("orders.xlsx", data, XLSX_TYPE)

    kept, note = split_note(file.text_content)
    assert (kept.rsplit("\n", 1)[1], note) == (last, "")
    block, cut = shown(file.name, XLSX_TYPE, file.text_content)
    assert cut is None
    assert "kept" not in block


@pytest.mark.django_db
@pytest.mark.parametrize("numbered", [True, False])
@pytest.mark.parametrize("dimension", ["A1:C51", ""])
def test_cells_without_an_address_are_counted(upload, dimension, numbered):
    """Some programs leave it out. None of 50 orders was in the message, only commas."""
    texts = '<c t="inlineStr"><is><t>{}</t></is></c>'
    lines = [[texts.format(name) for name in ("id", "city", "amount")]]
    lines += [
        [f"<c><v>{n}</v></c>", texts.format("Berlin"), f"<c><v>{n * 10}</v></c>"]
        for n in range(1, 51)
    ]
    rows = "".join(
        row(number, *cells) if numbered else f"<row>{''.join(cells)}</row>"
        for number, cells in enumerate(lines, 1)
    )
    file = upload("orders.xlsx", raw_workbook(rows, dimension=dimension), XLSX_TYPE)

    assert shown(file.name, XLSX_TYPE, file.text_content)[1] is None
    kept, _ = split_note(file.text_content, XLSX_TYPE)
    orders = [f"{n},Berlin,{n * 10}" for n in range(1, 51)]
    assert kept.split("\n") == ["## Sheet: S1", "id,city,amount", *orders]


def test_a_cell_without_an_address_follows_the_one_before_it():
    assert (
        read_checked(raw_workbook('<row><c r="C1"><v>1</v></c><c><v>2</v></c></row>'))
        == "## Sheet: S1\n,,1,2"
    )


@pytest.mark.parametrize(
    ("dimension", "rows"),
    [
        # As it was: filled up to the last column with a value.
        ("A1:J300", ["1,,", "2,,", "3,,9"]),
        # Each as long as it is, but not beyond that column.
        ("", ["1,,", "2", "3,,9"]),
    ],
)
def test_one_long_row_makes_others_longer_only_if_the_sheet_says_its_size(
    dimension, rows
):
    data = raw_workbook(
        row(1, cell("A1", 1), cell("J1"))
        + row(2, cell("A2", 2))
        + row(3, cell("A3", 3), cell("C3", 9), cell("J3")),
        dimension=dimension,
    )
    assert read_checked(data).split("\n")[1:] == rows


def test_a_long_row_of_an_unsized_sheet_takes_no_row_away():
    """300 orders with one note far to the right: 198 of them were kept."""
    rows = "".join(
        row(n, cell(f"A{n}", n), *([cell("BYB7", 5)] if n == 7 else []))
        for n in range(1, 301)
    )
    kept = read_checked(raw_workbook(rows, dimension=""))
    assert kept.count("\n") == 300 and kept.endswith("\n300")


@pytest.mark.django_db
def test_formulas_without_a_stored_result_are_told(upload):
    """A script wrote the file. The sums were empty cells of a whole workbook."""
    rows = [("a", "b", "sum"), *((n, 2, f"=A{n}+B{n}") for n in range(2, 14))]
    file = upload("sums.xlsx", workbook(Orders=rows, More=[("=1+1",)]), XLSX_TYPE)

    told = "13 cells hold a formula without a stored result."
    assert f"[This workbook was kept whole. {told}" in file.text_content
    block, cut = shown(file.name, XLSX_TYPE, file.text_content)
    assert cut is None
    assert told in block.split("```")[0]
    assert "\n2,2,\n" in body(block)


@pytest.mark.parametrize(
    ("inside", "told"),
    [
        ("<f>A1</f><v>7</v>", 0),
        # Excel: the result is an empty text.
        ('" t="str"><f>A1</f><v></v>', 0),
        ("<f>A1</f><v></v>", 1),
        ("<f>A1</f>", 1),
        ('<f t="shared" si="0"/>', 1),
        ("<v></v>", 0),
    ],
)
def test_which_formulas_have_no_result(inside, told):
    opening = '<c r="B1' if inside.startswith('"') else '<c r="B1">'
    data = raw_workbook(row(1, cell("A1", 1), f"{opening}{inside}</c>", cell("C1", 3)))
    archive, last_cells = checked(data)
    with archive:
        text = read(archive.read(), last_cells=last_cells)
    assert ("1 cell holds a formula without a stored result." in text) is bool(told)
    assert split_note(text)[1] == ""


@pytest.mark.django_db
def test_a_cut_workbook_tells_of_its_formulas_too(upload, monkeypatch):
    monkeypatch.setattr(falcon_views.FileUploadView, "MAX_XLSX_ROWS_PER_SHEET", 2)
    file = upload("a.xlsx", workbook(S=[(1, "=A1"), (2, 2), (3, 3)]), XLSX_TYPE)
    _, note = split_note(file.text_content)
    assert "the first 2 of its 3 rows were kept. 1 cell holds a formula" in note


@pytest.mark.django_db
@pytest.mark.parametrize("value", [None, 2])
def test_a_tiny_workbook_cannot_keep_a_worker_busy(upload, value):
    """The reading ends by its own limit, however large a sheet says that it is."""
    rows = row(1, cell("A1", 1)) + row(50_000, cell("XFD50000", value))
    data = raw_workbook(rows, dimension="A1:XFD1048576", sheets=20)
    assert len(data) < 20_000

    started = time.process_time()
    kept, note = split_note(upload("tiny.xlsx", data, XLSX_TYPE).text_content)

    assert time.process_time() - started < 20
    assert kept.startswith("## Sheet: S1\n1")
    # Nothing but formats is missing in one of them, a value in the other.
    assert bool(note) is (value is not None)


def changed(data, name, edit):
    """The workbook with one of its parts changed."""
    out = io.BytesIO()
    with ZipFile(io.BytesIO(data)) as source, ZipFile(out, "w", ZIP_DEFLATED) as target:
        for one in source.namelist():
            part = source.read(one)
            if one == name:
                assert (new := edit(part.decode()).encode()) != part
                part = new
            target.writestr(one, part)
    return out.getvalue()


@pytest.mark.django_db
def test_a_sheet_with_many_names_is_read_once(upload):
    """Each part of a workbook is loaded once, however often the list names it."""
    data = raw_workbook(f"<row><c><v>5</v></c>{'<c/>' * 100_000}</row>", dimension="")
    data = changed(
        data,
        "xl/workbook.xml",
        lambda book: re.sub(
            r'(<sheet [^>]*name=")S1("[^>]*/>)',
            lambda found: "".join(f"{found[1]}S{n}{found[2]}" for n in range(1, 31)),
            book,
        ),
    )
    assert len(data) < 6_000

    started = time.thread_time()
    text = upload("names.xlsx", data, XLSX_TYPE).text_content

    assert time.thread_time() - started < 8
    assert split_note(text) == ("## Sheet: S1\n5", "")


def checked(data):
    """The archive as the upload checks it, and the last cells it finds."""
    view, last_cells = falcon_views.FileUploadView, {}
    archive = falcon_views._prepare_office_archive(
        data,
        max_expanded_bytes=view.MAX_OFFICE_EXPANDED_BYTES,
        max_parts=view.MAX_OFFICE_ARCHIVE_PARTS,
        max_xml_elements=view.MAX_OFFICE_XML_ELEMENTS,
        max_xml_depth=view.MAX_OFFICE_XML_DEPTH,
        max_worksheet_elements=view.MAX_XLSX_WORKSHEET_ELEMENTS,
        last_cells=last_cells,
    )
    return archive, last_cells


def read_checked(data):
    archive, last_cells = checked(data)
    with archive:
        text = read(archive.read(), last_cells=last_cells)
    kept, note = split_note(text)
    assert note == ""
    return kept


def read(data, **limits):
    book = falcon_views._load_workbook(io.BytesIO(data))
    return falcon_views._extract_xlsx_text(
        book,
        **{
            "max_chars": 400_000,
            "max_rows_per_sheet": 50_000,
            "max_total_rows": 100_000,
            "max_sheets": 20,
            "max_cells": 20_000_000,
            "max_seconds": 60,
            **limits,
        },
    )


TEXTS = "<r><t>x</t></r>" * 3_000


@pytest.mark.parametrize(
    "inside",
    [
        pytest.param(row(1, cell("A" * 2_000_000 + "1", 1)), id="letters"),
        pytest.param(
            f'<row><c t="inlineStr" r="A{"1" * 3_000_000}"><is>{TEXTS}</is></c></row>',
            id="digits above many texts",
        ),
    ],
)
def test_a_long_address_takes_no_time(inside):
    """The check of an upload takes its time from the size of the file."""
    data = raw_workbook(inside)
    assert len(data) < 30_000

    started = time.thread_time()
    archive, _ = checked(data)
    archive.close()

    assert time.thread_time() - started < 3


@pytest.mark.django_db
def test_an_error_does_not_store_the_address_it_quotes(upload):
    data = raw_workbook(row(1, cell("A" * 100_000 + "1", 1)))
    text = upload("tiny.xlsx", data, XLSX_TYPE).text_content
    assert text.startswith("Failed to parse Excel: ")
    assert len(text) < 400


@pytest.mark.parametrize("name", ["xl/worksheets/sheet1.xml", "xl/styles.xml"])
def test_a_long_namespace_is_refused_where_it_is_declared(name):
    """A real namespace has about 100 characters."""
    part = f'<worksheet xmlns="{"u" * 1_000_000}">{"<a/>" * 100_000}</worksheet>'
    data = io.BytesIO(raw_workbook(row(1, cell("A1", 1))))
    with ZipFile(data) as source:
        parts = {one: source.read(one) for one in source.namelist()}
    with ZipFile(data := io.BytesIO(), "w", ZIP_DEFLATED) as out:
        for one, content in (parts | {name: part.encode()}).items():
            out.writestr(one, content)

    started = time.thread_time()
    with pytest.raises(falcon_views._OfficeArchiveError, match="namespace"):
        checked(data.getvalue())

    assert time.thread_time() - started < 3


def test_many_types_of_one_part_are_kept_as_what_they_mean():
    """They were all gone through again for each of 4,096 parts of that name."""
    namespace = "http://schemas.openxmlformats.org/package/2006/relationships"
    links = "".join(
        f'<Relationship Id="r{n}" Type="http://x/{n}{end}" Target="a.bin"/>'
        for n in range(1_000)
        for end in ("/vmlDrawing", "/sharedStrings", "/other")
    )
    targets = {}
    falcon_views._validate_office_xml_part(
        io.BytesIO(
            f'<Relationships xmlns="{namespace}">{links}</Relationships>'.encode()
        ),
        remaining_elements=10_000,
        max_xml_depth=8,
        rels_filename="xl/_rels/workbook.xml.rels",
        rel_targets=targets,
    )
    assert targets == {"/xl/a.bin": {"/vmldrawing", "/sharedstrings", ""}}


def test_rows_that_are_never_handed_out_cannot_take_more_time_than_allowed():
    """openpyxl goes over rows that go down without giving one back."""
    rows = row(9, cell("A9", 5)) + '<row r="1"/>' * 400_000
    data = raw_workbook(rows, dimension="A1:A9")

    started = time.thread_time()
    kept, note = split_note(read(data, max_seconds=0.3))

    assert time.thread_time() - started < 2
    assert kept.endswith("\n5")
    assert "Of sheet S1 the first 9 rows were kept." in note


def test_a_sheet_ends_where_its_cells_are_used_up():
    data = raw_workbook(
        "".join(row(n, cell(f"J{n}", n)) for n in range(1, 101)), dimension="A1:J100"
    )
    kept, note = split_note(read(data, max_cells=111))
    assert kept.count("\n") == 10
    assert note == "Of sheet S1 the first 10 rows were kept."


@pytest.mark.django_db
@pytest.mark.parametrize("orders", [[], [("id",), (1,)]])
def test_a_sheet_without_stored_values_is_named(upload, orders):
    """Falcon could say that there is no sheet Totals, which the customer sees."""
    formulas = [("=SUM(Orders!A:A)",), ("=COUNT(Orders!A:A)",)]
    data = workbook(**({"Orders": orders} if orders else {}), Totals=formulas, Last=[])
    file = upload("orders.xlsx", data, XLSX_TYPE)

    kept, note = split_note(file.text_content, XLSX_TYPE)
    named = "## Sheet: Totals\n(no stored values)\n\n## Sheet: Last\n(no stored values)"
    assert kept == ("## Sheet: Orders\nid\n1\n\n" if orders else "") + named
    assert note == ""
    assert shown(file.name, XLSX_TYPE, file.text_content)[1] is None


def with_a_chart_sheet(*, at=None, state="visible"):
    """Orders and Q2, and a sheet that is a chart."""
    import openpyxl
    from openpyxl.chart import BarChart, Reference

    book = openpyxl.load_workbook(
        io.BytesIO(workbook(Orders=[("id", "amount"), (1, 10)], Q2=[("May", 1781)]))
    )
    chart = BarChart()
    chart.title = "Sales"
    chart.add_data(Reference(book["Orders"], min_col=2, min_row=1, max_row=2))
    sheet = book.create_chartsheet("Sales chart", at)
    sheet.add_chart(chart)
    sheet.sheet_state = book["Q2"].sheet_state = state
    data = io.BytesIO()
    book.save(data)
    return data.getvalue()


def with_a_font(data):
    """The title of the chart in Comic Sans MS, as Excel writes it."""
    font = '<a:latin typeface="Comic Sans MS" pitchFamily="66" charset="0"/>'
    return changed(
        data,
        "xl/charts/chart1.xml",
        lambda chart: re.sub(
            r"(<a:r>)(?:<a:rPr */>)?", rf"\1<a:rPr>{font}</a:rPr>", chart
        ),
    )


def with_a_name(data):
    """A name of cells that belongs to the chart sheet alone."""
    name = '<definedName name="Rate" localSheetId="0">Orders!$B$2</definedName>'
    return changed(
        data,
        "xl/workbook.xml",
        lambda book: re.sub(
            r"<definedNames */>|(?=<calcPr)",
            f"<definedNames>{name}</definedNames>",
            book,
            count=1,
        ),
    )


def with_another_kind(part, content_type, relationship):
    """Orders and Q2, where the part of Q2 is a sheet of another kind."""
    kinds = (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml",
        "http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet",
    )
    data = io.BytesIO()
    book = workbook(Orders=[("id", "amount"), (1, 10)], Q2=[("x",)])
    with ZipFile(io.BytesIO(book)) as source, ZipFile(data, "w", ZIP_DEFLATED) as out:
        for name in source.namelist():
            text = source.read(name).decode()
            if name == "xl/worksheets/sheet2.xml":
                text = part
            # Of its own element only, which names the part as well.
            text = re.sub(
                r"<(?:Override|Relationship) [^>]*sheet2\.xml[^>]*>",
                lambda found: (
                    found[0]
                    .replace(kinds[0], content_type)
                    .replace(kinds[1], relationship)
                ),
                text,
            )
            out.writestr(name, text)
    return data.getvalue()


DIALOG = with_another_kind(
    f'<dialogsheet xmlns="{NAMESPACE}"><sheetPr/></dialogsheet>',
    "application/vnd.openxmlformats-officedocument.spreadsheetml.dialogsheet+xml",
    "http://schemas.openxmlformats.org/officeDocument/2006/relationships/dialogsheet",
)


def macros(result):
    return with_another_kind(
        '<xm:macrosheet xmlns:xm="http://schemas.microsoft.com/office/excel/2006/main" '
        f'xmlns="{NAMESPACE}"><sheetData><row r="1"><c r="A1"><f>HALT()</f>{result}</c>'
        "</row></sheetData></xm:macrosheet>",
        "application/vnd.ms-excel.macrosheet+xml",
        "http://schemas.microsoft.com/office/2006/relationships/xlMacrosheet",
    )


CELLS = "## Sheet: Orders\nid,amount\n1,10"
CHART = "## Sheet: Sales chart\n(a chart, no cells)"
MAY = "## Sheet: Q2\nMay,1781"


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("data", "sheets"),
    [
        pytest.param(with_a_chart_sheet(), [CELLS, MAY, CHART], id="chart last"),
        pytest.param(with_a_chart_sheet(at=0), [CHART, CELLS, MAY], id="chart first"),
        pytest.param(
            with_a_font(with_a_chart_sheet()), [CELLS, MAY, CHART], id="chart font"
        ),
        pytest.param(
            with_a_name(with_a_chart_sheet(at=0)), [CHART, CELLS, MAY], id="chart name"
        ),
        pytest.param(
            with_a_chart_sheet(at=1, state="hidden"), [CELLS, CHART, MAY], id="hidden"
        ),
        pytest.param(
            with_a_chart_sheet(at=1, state="veryHidden"),
            [CELLS, CHART, MAY],
            id="very hidden",
        ),
        pytest.param(DIALOG, [CELLS, "## Sheet: Q2\n(no stored values)"], id="dialog"),
        pytest.param(macros("<v>7</v>"), [CELLS, "## Sheet: Q2\n7"], id="macros"),
        pytest.param(
            macros(""), [CELLS, "## Sheet: Q2\n(no stored values)"], id="only macros"
        ),
    ],
)
def test_a_sheet_that_is_no_worksheet_takes_no_data_away(upload, data, sheets):
    """One chart sheet, and nothing of the workbook was read."""
    file = upload("orders.xlsx", data, XLSX_TYPE)

    assert split_note(file.text_content, XLSX_TYPE) == ("\n\n".join(sheets), "")
    assert shown(file.name, XLSX_TYPE, file.text_content)[1] is None


@pytest.mark.django_db
def test_a_new_workbook_of_200_rows_is_whole(upload):
    rows = [(number,) for number in range(1, 201)]
    file = upload("orders.xlsx", workbook(Orders=rows), XLSX_TYPE)
    assert shown(file.name, XLSX_TYPE, file.text_content)[1] is None


def old_workbook(*rows_of_sheets):
    """What was kept of an upload before January 2027, without a word about the rest."""
    return "\n\n".join(
        f"## Sheet: S{number}\n" + "\n".join(map(str, range(1, rows + 1)))
        for number, rows in enumerate(rows_of_sheets, 1)
    )


@pytest.mark.parametrize("rows", [(200,), (3, 200), (190,) * 5 + (50,), (1,) * 20])
def test_an_old_workbook_at_a_limit_says_what_is_not_known(rows):
    """'199 orders' of 350, in every later question of the chat."""
    block, cut = shown("old.xlsx", XLSX_TYPE, old_workbook(*rows))

    assert "CUT FILE 1, PERHAPS SHOWN IN PART" in block
    assert "Whether it has more than is shown here is not known." in block
    assert "goes on" not in block
    for note in (cut_files_note([cut]), cut_files_note([cut], {1: "r1"})):
        assert "may be all of it or only its beginning" in note
        assert "read_result" not in note


@pytest.mark.parametrize("rows", [(199,), (50, 60), (1,) * 19])
def test_an_old_workbook_below_the_limits_is_whole(rows):
    assert shown("old.xlsx", XLSX_TYPE, old_workbook(*rows))[1] is None


@pytest.mark.parametrize("line", ["0\n", ",\n", '"a",1\r\n'])
def test_counting_millions_of_rows_takes_no_memory(line):
    import tracemalloc

    table = line * 300_000
    tracemalloc.start()
    try:
        kept = keep_text(table, 100_000, table=True)
        assert tracemalloc.get_traced_memory()[1] < 3_000_000
    finally:
        tracemalloc.stop()
    assert "299,999 rows below line 1" in kept


@pytest.mark.parametrize(
    ("table", "rows"),
    [
        ("a\n1\n2", 2),
        ("a\n1\n2\n", 2),
        ("a\n\n1\n\n\n2\n", 2),
        ("a\r1\r2\r", 2),
        ("a\r\n1\r\n", 1),
        ('a\n"1\n2\n3"\n4\n', 2),
        ("\na\n1\n", 1),
    ],
)
def test_rows_are_counted_as_a_table_program_counts_them(table, rows):
    _, _, records = _count_rows(table, 0, len(table), 1)
    assert records - 1 == rows


@pytest.mark.django_db
def test_a_pdf_says_how_many_pages_were_read(upload, monkeypatch):
    import contextlib

    page = SimpleNamespace(extract_text=lambda: "A page.")
    monkeypatch.setattr(
        "pdfplumber.open",
        lambda *a, **kw: contextlib.nullcontext(SimpleNamespace(pages=[page] * 120)),
    )
    file = upload("book.pdf", b"%PDF-1.7 synthetic", "application/pdf")
    kept, note = split_note(file.text_content)
    assert kept.endswith("--- Page 50 ---\nA page.")
    assert note == "The file has 120 pages. Text was taken from its first 50 pages."


def word(fill, **limits):
    """What is kept of a Word file that ``fill`` writes."""
    import docx

    document = docx.Document()
    fill(document)
    data = io.BytesIO()
    document.save(data)
    view = falcon_views.FileUploadView
    return falcon_views._extract_docx_text(
        docx.Document(data),
        **{
            "max_chars": view.MAX_TEXT_CONTENT_CHARS,
            "max_paragraphs": view.MAX_DOCX_PARAGRAPHS,
            "max_seconds": 60,
            **limits,
        },
    )


def table_of(parent, rows):
    table = parent.add_table(len(rows), len(rows[0]))
    for line, texts in zip(table.rows, rows, strict=True):
        for one, content in zip(line.cells, texts, strict=True):
            one.text = content
    return table


@pytest.mark.django_db
def test_the_tables_of_a_word_file_are_read(upload):
    """They were left out without a word, and a file of only a table was empty."""
    import docx

    document = docx.Document()
    table_of(document, [["Plan", "Price"], ["Gold, yearly", "99\nper month"]])
    data = io.BytesIO()
    document.save(data)
    file = upload(
        "prices.docx", data.getvalue(), falcon_views.FileUploadView.DOCX_CONTENT_TYPE
    )
    assert file.text_content == 'Plan,Price\n"Gold, yearly","99\nper month"'


def test_paragraphs_and_tables_keep_their_order():
    def fill(document):
        document.sections[0].header.paragraphs[0].text = "HEADER"
        document.add_paragraph("Before")
        table_of(document, [["a", "b"], ["", ""], ["1", "2"]])
        document.add_paragraph("Between")
        table_of(document, [["c"]])
        document.add_paragraph("After")

    assert word(fill) == "Before\na,b\n1,2\nBetween\nc\nAfter"


def test_merged_cells_have_their_text_once_and_columns_their_place():
    def fill(document):
        table = table_of(
            document,
            [["Region", "Q1", "Q2"], ["North", "1", "2"], ["", "3", "4"], ["", "", ""]],
        )
        table.cell(1, 0).merge(table.cell(2, 0))
        total = table.cell(3, 0).merge(table.cell(3, 1))
        total.text = "Total"
        table.cell(3, 2).text = "10"

    assert word(fill) == "Region,Q1,Q2\nNorth,1,2\n,3,4\nTotal,,10"


def test_a_table_in_a_cell_is_read_once():
    def fill(document):
        table = table_of(document, [["Plan", "x"], ["Gold", "y"]])
        inner = table.cell(1, 1)
        inner.text = 'Says "yes"'
        table_of(inner, [["from", "to"], ["1", "9"]])

    assert word(fill) == 'Plan,x\nGold,"Says ""yes""\nfrom | to\n1 | 9"'


def test_what_stands_in_a_form_field_is_read():
    def fill(document):
        from docx.oxml import OxmlElement

        document.add_paragraph("Name")
        for part in (
            document.add_paragraph("Ada")._p,
            table_of(document, [["in", "a field"]])._tbl,
            table_of(document, [["a", "b"]]).rows[0]._tr,
        ):
            field, content = OxmlElement("w:sdt"), OxmlElement("w:sdtContent")
            part.addprevious(field)
            field.append(content)
            content.append(part)

    assert word(fill) == "Name\nAda\nin,a field\na,b"


def word_xml(inside):
    """What is kept of a Word file with this XML for its body."""
    from docx.oxml import parse_xml

    body = parse_xml(f'<w:body xmlns:w="{falcon_views._W[1:-1]}">{inside}</w:body>')
    return falcon_views._extract_docx_text(
        SimpleNamespace(element=SimpleNamespace(body=body)),
        max_chars=1_000_000,
        max_paragraphs=5_000,
        max_seconds=10,
    )


def run_of(text, tag="t"):
    return f'<w:r><w:{tag} xml:space="preserve">{text}</w:{tag}></w:r>'


CHANGE = 'w:id="1" w:author="Ada"'
FIELD = "<w:sdt><w:sdtPr/><w:sdtContent>{}</w:sdtContent></w:sdt>"
# A form field of older versions: what was filled in stands between its marks.
OLD_FIELD = (
    '<w:r><w:fldChar w:fldCharType="begin"/></w:r>'
    f"{run_of(' FORMTEXT ', 'instrText')}"
    '<w:r><w:fldChar w:fldCharType="separate"/></w:r>'
    f"{run_of('Ada')}"
    '<w:r><w:fldChar w:fldCharType="end"/></w:r>'
)


@pytest.mark.parametrize(
    ("inside", "text"),
    [
        pytest.param(FIELD.format(run_of("Ada")), "Ada", id="content control"),
        pytest.param(OLD_FIELD, "Ada", id="form field"),
        pytest.param(
            f'<w:fldSimple w:instr="AUTHOR">{run_of("Ada")}</w:fldSimple>',
            "Ada",
            id="simple field",
        ),
        pytest.param(f"<w:ins {CHANGE}>{run_of('Ada')}</w:ins>", "Ada", id="inserted"),
        pytest.param(
            f"<w:del {CHANGE}>{run_of('Bob', 'delText')}</w:del>", "", id="deleted"
        ),
        pytest.param(
            f"<w:ins {CHANGE}><w:del {CHANGE}>{run_of('Bob', 'delText')}</w:del>"
            f"{run_of('Ada')}</w:ins>",
            "Ada",
            id="inserted and deleted",
        ),
        pytest.param(
            f"<w:moveFrom {CHANGE}>{run_of('Ada')}</w:moveFrom>", "", id="moved away"
        ),
        pytest.param(
            f"<w:moveTo {CHANGE}>{run_of('Ada')}</w:moveTo>", "Ada", id="moved here"
        ),
        pytest.param(
            f"<w:hyperlink>{FIELD.format(run_of('Ada'))}</w:hyperlink>",
            "Ada",
            id="field in a link",
        ),
    ],
)
@pytest.mark.parametrize("place", ["paragraph", "cell"])
def test_what_stands_inside_a_paragraph_is_read_in_its_place(inside, text, place):
    """Of "Name: Ada, 36" the name was missing without a word."""
    part = f"<w:p>{run_of('Name: ')}{inside}{run_of('; 36')}</w:p>"
    if place == "cell":
        part = f"<w:tbl><w:tr><w:tc>{part}</w:tc></w:tr></w:tbl>"
    assert word_xml(part) == f"Name: {text}; 36"


def test_a_word_file_has_limits_for_its_tables_too():
    def fill(document):
        table_of(document, [[str(number)] for number in range(30)])

    kept, note = split_note(word(fill, max_paragraphs=20))
    assert kept.endswith("\n19")
    assert note == "Its first 20 paragraphs and table rows were kept."
    kept, note = split_note(word(fill, max_chars=21))
    assert (len(kept), note) == (21, "Its first 21 characters were kept.")
    assert "Its first 0 paragraphs" in word(fill, max_seconds=-1)


def test_tables_in_tables_cannot_take_all_time_or_memory():
    """Quotes that are quoted again at each level would double forty times."""
    from docx.oxml import parse_xml

    namespace = falcon_views._W[1:-1]
    inside = '<w:p><w:r><w:t>"</w:t></w:r></w:p>' * 5_000
    for _ in range(38):
        inside = f"<w:tbl><w:tr><w:tc>{inside}<w:p/></w:tc></w:tr></w:tbl>"
    wide = '<w:tc><w:tcPr><w:gridSpan w:val="2000000000"/></w:tcPr><w:p/></w:tc>'
    row = f"<w:tbl><w:tr>{wide * 1_000}</w:tr></w:tbl>"
    body = parse_xml(f'<w:body xmlns:w="{namespace}">{inside}{row}</w:body>')
    document = SimpleNamespace(element=SimpleNamespace(body=body))

    started = time.thread_time()
    text = falcon_views._extract_docx_text(
        document, max_chars=1_000_000, max_paragraphs=5_000, max_seconds=10
    )

    assert time.thread_time() - started < 5
    assert text.count('"') == 10_002


# ── The chat ──


@pytest.mark.django_db(transaction=True)
def test_a_cut_file_goes_to_the_run_now_and_on_a_follow_up(chat, user, workspace):  # noqa: F811
    def attach(name, content):
        file = _upload(
            user, user.organization, workspace, name=name, text_content=content
        )
        return str(file.id)

    run = chat.say("Sum?", attach("orders.csv", ORDERS), attach("small.csv", "a\n1"))
    assert "CUT FILE 1, SHOWN IN PART: line 1" in run.text
    assert "small.csv (text/csv" in run.text
    (cut,) = run.cut_files
    assert cut.text == ORDERS
    chat.answer()

    run = chat.say("And this one?", attach("more.csv", ORDERS))
    assert [cut.number for cut in run.cut_files] == [1, 2]
    first, second = (
        re.search(rf"\[([^\[]*?): {name} [^\[]*?CUT FILE (\d),", run.text).groups()
        for name in ("more.csv", "orders.csv")
    )
    assert first == ("Attached file", "1")
    assert second == ("Previously attached file in this conversation", "2")


@pytest.mark.django_db(transaction=True)
def test_a_file_beyond_the_room_of_a_turn_is_shown_but_not_kept(
    chat,  # noqa: F811
    user,
    workspace,
    monkeypatch,
):
    monkeypatch.setattr(falcon_consumers, "MAX_FILE_CHARS_PER_TURN", 30_000)
    files = [
        _upload(user, user.organization, workspace, name=name, text_content=ORDERS)
        for name in ("one.csv", "two.csv")
    ]
    run = chat.say("Sum?", *(str(file.id) for file in files))

    one, two = run.cut_files
    assert one.goes_on and one.all_kept
    assert not two.goes_on and len(two.text) < 21_000
    assert f"These are the first of the {len(ORDERS):,} characters" in run.text


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("cut_files", [None, [CutFile(1, "kept", (), True)]])
async def test_the_consumer_hands_the_cut_files_to_the_run(
    user, workspace, conversation, monkeypatch, cut_files
):
    received = {}

    class Loop:
        def __init__(self, **kwargs):
            self.llm_client = SimpleNamespace()

        async def run(self, **kwargs):
            received.update(kwargs)
            raise RuntimeError("far enough")

    buffer = MagicMock()
    buffer.is_stop_requested.return_value = False
    monkeypatch.setattr(falcon_consumers, "AgentLoop", Loop)
    monkeypatch.setattr(falcon_consumers, "StreamBuffer", lambda _id: buffer)
    monkeypatch.setattr(
        falcon_consumers, "check_usage", lambda *a: SimpleNamespace(allowed=True)
    )
    consumer = _consumer(user, user.organization, workspace)
    consumer.send_json = AsyncMock()
    consumer._has_global_workspace_access = AsyncMock(return_value=False)
    consumer._get_conversation_and_history = AsyncMock(return_value=(conversation, []))

    await consumer._run_agent(
        str(conversation.id), "Sum?", "", "a file", cut_files=cut_files
    )

    assert received["user_message"].startswith("Sum?")
    assert received.get("cut_files") == cut_files


CUT = show_file(
    "Attached file", "orders.csv", "text/csv", len(ORDERS), ORDERS, number=1
)


def last_user_text(turn):
    return next(
        message["content"]
        for message in reversed(turn.requests[0]["messages"])
        if message["role"] == "user"
    )


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
@pytest.mark.parametrize("engine", LOOPS)
async def test_the_model_is_told_that_it_saw_a_part(
    falcon_context, conversation, engine
):
    block, cut = CUT
    turn = await run_turn(
        falcon_context,
        conversation,
        f"Sum the amounts\n\n{block}",
        text("Of 1,416 rows."),
        engine=engine,
        cut_files=[cut],
        typed_message="Sum the amounts",
        initial_outside_content=True,
    )
    said = last_user_text(turn)
    assert block in said
    assert "say how much of it you read" in said.split(block)[1]
    assert ("the rest cannot be read here" in said) is not engine.v2
    assert bool(READ_CALL.search(said)) is engine.v2


@pytest.mark.django_db(transaction=True)
@pytest.mark.asyncio
async def test_a_v2_run_reads_the_rest_of_the_file(falcon_context, conversation):
    block, cut = CUT
    ((_, at),) = cut.goes_on
    turn = await run_turn(
        falcon_context,
        conversation,
        f"Sum the amounts\n\n{block}",
        calls(("read_result", {"handle": "r1", "offset": at})),
        calls(("read_result", {"handle": "r1", "contains": "1500,Berlin"})),
        text("All 1,500 rows."),
        engine=V2,
        cut_files=[cut],
        typed_message="Sum the amounts",
        initial_outside_content=True,
    )
    handle, offset = READ_CALL.search(last_user_text(turn)).groups()
    assert (handle, int(offset)) == ("r1", at)
    rest, found = tool_messages(turn.requests[2])
    seen = [line for line in rest.split("\n") if re.fullmatch(r"\d+,Berlin,\d+", line)]
    assert "\n".join(seen) == ORDERS[at:].rstrip("\n")
    assert "1500,Berlin,45" in found
    assert turn.result["content"] == "All 1,500 rows."
    assert "r1" in json.dumps(turn.tool_calls)


def test_a_part_without_a_handle_is_never_offered_to_read():
    cut = CutFile(3, "kept", (), all_kept=False)
    assert "CUT FILE 3: the rest cannot be read here" in cut_files_note(
        [cut], {1: "r1"}
    )
