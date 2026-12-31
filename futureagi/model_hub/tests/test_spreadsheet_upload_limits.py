from io import BytesIO
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from openpyxl import Workbook

from model_hub.utils import spreadsheet_reader
from model_hub.utils.file_reader import FileProcessor
from model_hub.utils.ground_truth_parser import parse_ground_truth_file


@pytest.fixture
def workbook_file():
    book = Workbook(write_only=True)
    sheet = book.create_sheet()
    sheet.append(["label", "score"])
    sheet.append(["sample", 7])
    sheet.append(["other"])
    upload = BytesIO()
    upload.name = "sample.xlsx"
    book.save(upload)
    book.close()
    upload.seek(0)
    return upload


def assert_refused(upload, message):
    frame, error = FileProcessor.process_file(upload)
    assert frame is None
    assert error == message
    upload.seek(0)
    with pytest.raises(ValueError) as caught:
        parse_ground_truth_file(upload, upload.name)
    assert caught.value.args == (message,)


@pytest.mark.unit
def test_xlsx_rejects_expansion_before_opening_workbook(workbook_file, monkeypatch):
    # Scale the budget down so a small, valid workbook crosses it on expansion.
    limit = len(workbook_file.getvalue()) + 1
    with ZipFile(workbook_file) as archive:
        assert sum(part.file_size for part in archive.infolist()) > limit
    monkeypatch.setattr(spreadsheet_reader, "MAX_EXPANDED_BYTES", limit)
    loader = Mock(wraps=spreadsheet_reader.load_workbook)
    monkeypatch.setattr(spreadsheet_reader, "load_workbook", loader)
    assert_refused(workbook_file, "Excel file exceeds the expanded size limit.")
    loader.assert_not_called()


@pytest.mark.unit
def test_ground_truth_xlsx_with_missing_first_row():
    book = Workbook()
    book.active["A2"] = "sample"
    book.active["B2"] = 7
    upload = BytesIO()
    book.save(upload)
    book.close()
    upload.seek(0)

    columns, rows = parse_ground_truth_file(upload, "sample.xlsx")

    assert columns == ["column_0", "column_1"]
    assert rows == [{"column_0": "sample", "column_1": 7}]


@pytest.mark.unit
def test_ground_truth_xlsx_generated_header_preserves_named_column():
    book = Workbook(write_only=True)
    sheet = book.create_sheet()
    sheet.append(["column_1"])
    sheet.append(["approved", 7])
    upload = BytesIO()
    book.save(upload)
    book.close()
    upload.seek(0)

    columns, rows = parse_ground_truth_file(upload, "sample.xlsx")

    assert columns == ["column_1", "column_1_1"]
    assert rows == [{"column_1": "approved", "column_1_1": 7}]


@pytest.mark.unit
def test_xlsx_bounds_implicit_cells_before_loading(workbook_file, monkeypatch):
    sheet = (
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b"<sheetData><row><c/><c/><c/></row></sheetData></worksheet>"
    )
    upload = BytesIO()
    upload.name = workbook_file.name
    with ZipFile(workbook_file) as source, ZipFile(upload, "w") as target:
        for part in source.infolist():
            if part.filename == "xl/worksheets/sheet1.xml":
                target.writestr(part.filename, sheet)
            else:
                target.writestr(part.filename, source.read(part))
    upload.seek(0)
    monkeypatch.setattr(spreadsheet_reader, "MAX_CELLS", 2)
    loader = Mock(wraps=spreadsheet_reader.load_workbook)
    monkeypatch.setattr(spreadsheet_reader, "load_workbook", loader)

    assert_refused(upload, "Excel file exceeds the cell limit.")
    loader.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("name", "xml", "setting", "limit"),
    [
        (
            "xl/styles.xml",
            b"<styleSheet><cellXfs/></styleSheet>",
            "MAX_METADATA_BYTES",
            32,
        ),
        (
            "xl/worksheets/sheet2.xml",
            b'<worksheet xmlns="http://schemas.openxmlformats.org/'
            b'spreadsheetml/2006/main"><sheetData/><mergeCells>'
            b'<mergeCell ref="A1:B1"/></mergeCells></worksheet>',
            "MAX_METADATA_ELEMENTS",
            3,
        ),
    ],
    ids=["style-bytes", "sheet-metadata-elements"],
)
def test_xlsx_bounds_metadata_before_loading(monkeypatch, name, xml, setting, limit):
    upload = BytesIO()
    upload.name = "sample.xlsx"
    with ZipFile(upload, "w") as archive:
        archive.writestr(name, xml)
    monkeypatch.setattr(spreadsheet_reader, setting, limit)
    loader = Mock(wraps=spreadsheet_reader.load_workbook)
    monkeypatch.setattr(spreadsheet_reader, "load_workbook", loader)

    assert_refused(upload, "Excel file exceeds the metadata limit.")
    loader.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize(
    ("setting", "limit", "message"),
    [
        ("MAX_ROWS", 2, "Excel file exceeds the row limit."),
        ("MAX_CELLS", 5, "Excel file exceeds the cell limit."),
    ],
)
def test_xlsx_bounds_rows_and_padded_cells(
    workbook_file, monkeypatch, setting, limit, message
):
    monkeypatch.setattr(spreadsheet_reader, setting, limit)
    assert_refused(workbook_file, message)


@pytest.mark.unit
def test_xlsx_imports_at_row_and_cell_limits(workbook_file, monkeypatch):
    monkeypatch.setattr(spreadsheet_reader, "MAX_ROWS", 3)
    monkeypatch.setattr(spreadsheet_reader, "MAX_CELLS", 6)
    frame, error = FileProcessor.process_file(workbook_file)
    assert error is None
    assert frame["label"].tolist() == ["sample", "other"]
    assert frame["score"].iloc[0] == 7
    assert frame["score"].isna().iloc[1]

    workbook_file.seek(0)
    columns, rows = parse_ground_truth_file(workbook_file, workbook_file.name)
    assert columns == ["label", "score"]
    assert rows == [{"label": "sample", "score": 7}, {"label": "other", "score": ""}]


@pytest.mark.unit
def test_xlsx_rejects_too_many_zip_parts_before_loading_directory(monkeypatch):
    upload = BytesIO()
    upload.name = "many.xlsx"
    with ZipFile(upload, "w") as archive:
        for i in range(6):
            archive.writestr(f"xl/part_{i}.xml", b"<a/>")
    upload.seek(0)
    monkeypatch.setattr(spreadsheet_reader, "MAX_ZIP_PARTS", 4)
    zip_ctor = Mock(wraps=spreadsheet_reader.ZipFile)
    monkeypatch.setattr(spreadsheet_reader, "ZipFile", zip_ctor)

    assert_refused(upload, "Excel file contains too many parts.")
    zip_ctor.assert_not_called()


@pytest.mark.unit
def test_xlsx_counts_worksheet_metadata_against_metadata_byte_cap(monkeypatch):
    payload = "x" * 200
    sheet = (
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b"<sheetData/>"
        + f"<headerFooter><oddHeader>{payload}</oddHeader></headerFooter>".encode()
        + b"</worksheet>"
    )
    upload = BytesIO()
    upload.name = "ws_meta.xlsx"
    with ZipFile(upload, "w") as archive:
        archive.writestr("xl/worksheets/sheet1.xml", sheet)
    upload.seek(0)
    monkeypatch.setattr(spreadsheet_reader, "MAX_METADATA_BYTES", 100)
    loader = Mock(wraps=spreadsheet_reader.load_workbook)
    monkeypatch.setattr(spreadsheet_reader, "load_workbook", loader)

    assert_refused(upload, "Excel file exceeds the metadata limit.")
    loader.assert_not_called()


@pytest.mark.unit
def test_xlsx_rejects_sparse_row_wider_than_max_columns_before_loading(
    workbook_file, monkeypatch
):
    sheet = (
        b'<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        b'<sheetData><row r="1"><c r="XFE1"><v>1</v></c></row></sheetData></worksheet>'
    )
    upload = BytesIO()
    upload.name = workbook_file.name
    with ZipFile(workbook_file) as source, ZipFile(upload, "w") as target:
        for part in source.infolist():
            if part.filename == "xl/worksheets/sheet1.xml":
                target.writestr(part.filename, sheet)
            else:
                target.writestr(part.filename, source.read(part))
    upload.seek(0)
    loader = Mock(wraps=spreadsheet_reader.load_workbook)
    monkeypatch.setattr(spreadsheet_reader, "load_workbook", loader)

    assert_refused(upload, "Excel file exceeds the cell limit.")
    loader.assert_not_called()


@pytest.mark.unit
def test_xlsx_propagates_temp_storage_oserror_instead_of_invalid_format(
    workbook_file, monkeypatch
):
    def _failing_spool(*args, **kwargs):
        raise OSError("No space left on device")

    monkeypatch.setattr(spreadsheet_reader, "SpooledTemporaryFile", _failing_spool)

    with pytest.raises(OSError, match="No space left on device"):
        with spreadsheet_reader.open_upload_workbook(workbook_file):
            pass


@pytest.mark.unit
def test_xlsx_accepts_shared_strings_beyond_metadata_caps(workbook_file, monkeypatch):
    # Inject a realistic xl/sharedStrings.xml larger than MAX_METADATA_BYTES
    # and MAX_METADATA_ELEMENTS while keeping styles/workbook metadata tiny.
    entries = "".join(
        f"<si><t>entry-{i}-" + ("t" * 60) + "</t></si>" for i in range(400)
    )
    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        f'count="400" uniqueCount="400">{entries}</sst>'
    ).encode()
    upload = BytesIO()
    upload.name = "shared_strings.xlsx"
    with ZipFile(workbook_file) as source, ZipFile(upload, "w") as target:
        for part in source.infolist():
            target.writestr(part.filename, source.read(part))
        target.writestr("xl/sharedStrings.xml", sst_xml)
    upload.seek(0)

    monkeypatch.setattr(spreadsheet_reader, "MAX_METADATA_BYTES", 15_000)
    monkeypatch.setattr(spreadsheet_reader, "MAX_METADATA_ELEMENTS", 400)
    frame, error = FileProcessor.process_file(upload)
    assert error is None
    assert frame["label"].tolist() == ["sample", "other"]


@pytest.mark.unit
def test_open_upload_workbook_limit_error_type_and_overrides(
    workbook_file, monkeypatch
):
    assert issubclass(
        spreadsheet_reader.SpreadsheetLimitError, spreadsheet_reader.SpreadsheetError
    )

    with pytest.raises(spreadsheet_reader.SpreadsheetError) as format_err:
        with spreadsheet_reader.open_upload_workbook(BytesIO(b"not a workbook")):
            pass
    assert not isinstance(format_err.value, spreadsheet_reader.SpreadsheetLimitError)

    workbook_file.seek(0)
    with pytest.raises(spreadsheet_reader.SpreadsheetLimitError):
        with spreadsheet_reader.open_upload_workbook(
            workbook_file, max_expanded_bytes=16
        ):
            pass

    workbook_file.seek(0)
    monkeypatch.setattr(spreadsheet_reader, "MAX_ROWS", 1)
    monkeypatch.setattr(spreadsheet_reader, "MAX_CELLS", 2)
    with spreadsheet_reader.open_upload_workbook(
        workbook_file, max_rows=5, max_cells=10
    ) as workbook:
        rows = list(
            spreadsheet_reader.bounded_rows(workbook.active, max_rows=5, max_cells=10)
        )
    assert len(rows) == 3

    workbook_file.seek(0)
    with pytest.raises(spreadsheet_reader.SpreadsheetLimitError):
        with spreadsheet_reader.open_upload_workbook(workbook_file):
            pass
