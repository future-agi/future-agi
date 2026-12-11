from contextlib import closing, contextmanager
from tempfile import SpooledTemporaryFile
from xml.etree.ElementTree import Element, ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from defusedxml.ElementTree import iterparse
from openpyxl import load_workbook
from openpyxl.xml.constants import SHEET_MAIN_NS

MAX_EXPANDED_BYTES = 32 * 1024 * 1024
MAX_METADATA_BYTES = 2 * 1024 * 1024
MAX_METADATA_ELEMENTS = 50_000
MAX_ROWS = 50_000
MAX_COLUMNS = 16_384  # Excel worksheet width
MAX_ROW_ELEMENTS = 8 * MAX_COLUMNS  # Includes nested values and rich text.
MAX_CELLS = 500_000
_EXPANDED_SIZE_ERROR = "Excel file exceeds the expanded size limit."
_METADATA_ERROR = "Excel file exceeds the metadata limit."
_SHEET = f"{{{SHEET_MAIN_NS}}}worksheet"
_SHEET_DATA = f"{{{SHEET_MAIN_NS}}}sheetData"
_ROW = f"{{{SHEET_MAIN_NS}}}row"


class SpreadsheetError(ValueError):
    def __init__(self, message: str):
        super().__init__(message)
        self.public_message = message


def _check_part(stream, part):
    """Bound XML structures before the workbook reader materializes them."""
    named_xml = part.filename.lower().endswith((".xml", ".rels"))
    sheet_path = part.filename.startswith("xl/worksheets/")
    oversized = part.file_size > MAX_METADATA_BYTES
    if named_xml and oversized and not sheet_path:
        raise SpreadsheetError(_METADATA_ERROR)

    stack: list[Element] = []
    root = None
    in_row = False
    rows = cells = row_cells = row_elements = metadata_elements = 0
    try:
        for event, element in iterparse(stream, ("start", "end"), forbid_dtd=True):
            if event == "end":
                if in_row and len(stack) == 3:
                    in_row = False
                stack.pop()
                if stack:
                    stack[-1].remove(element)
                element.clear()
                continue

            if not stack:
                root = element.tag
                if oversized and not (sheet_path and root == _SHEET):
                    raise SpreadsheetError(_METADATA_ERROR)
            if len(stack) >= 128:
                raise SpreadsheetError(_METADATA_ERROR)
            if (
                root == _SHEET
                and len(stack) == 2
                and stack[-1].tag == _SHEET_DATA
                and element.tag == _ROW
            ):
                in_row = True
                rows += 1
                if rows > MAX_ROWS:
                    raise SpreadsheetError("Excel file exceeds the row limit.")
                row_cells = row_elements = 0
            elif in_row:
                row_elements += 1
                if row_elements > MAX_ROW_ELEMENTS:
                    raise SpreadsheetError(_METADATA_ERROR)
                # Each direct child occupies a cell, even without a coordinate.
                if len(stack) == 3:
                    cells += 1
                    row_cells += 1
                    if cells > MAX_CELLS or row_cells > MAX_COLUMNS:
                        raise SpreadsheetError("Excel file exceeds the cell limit.")
            else:
                # Includes styles, shared strings and all non-row sheet sections.
                metadata_elements += 1
                if metadata_elements > MAX_METADATA_ELEMENTS:
                    raise SpreadsheetError(_METADATA_ERROR)
            stack.append(element)
    except ParseError:
        # Packages may also contain binary parts such as thumbnails.
        if root is not None or named_xml:
            raise


@contextmanager
def open_upload_workbook(file_obj):
    """Bound every workbook part, including metadata read before the first row."""
    try:
        with SpooledTemporaryFile(max_size=1024 * 1024) as checked:
            with ZipFile(file_obj) as source, ZipFile(checked, "w") as target:
                parts = source.infolist()
                if len(parts) > 4096:
                    raise SpreadsheetError("Excel file contains too many parts.")
                if sum(part.file_size for part in parts) > MAX_EXPANDED_BYTES:
                    raise SpreadsheetError(_EXPANDED_SIZE_ERROR)
                # Read in bounded chunks; give the XML reader only stored members
                # whose sizes were measured while copying, not supplied by the upload.
                remaining = MAX_EXPANDED_BYTES
                for part in parts:
                    if part.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
                        raise SpreadsheetError("Unsupported Excel file compression.")
                    with (
                        source.open(part) as src,
                        target.open(part.filename, "w") as dst,
                    ):
                        while chunk := src.read(64 * 1024):
                            remaining -= len(chunk)
                            if remaining < 0:
                                raise SpreadsheetError(_EXPANDED_SIZE_ERROR)
                            dst.write(chunk)
            with ZipFile(checked) as archive:
                for part in archive.infolist():
                    with archive.open(part) as stream:
                        _check_part(stream, part)
            checked.seek(0)
            with closing(
                load_workbook(checked, read_only=True, data_only=True, keep_links=False)
            ) as workbook:
                yield workbook
    except SpreadsheetError:
        raise
    except Exception as exc:
        raise SpreadsheetError("Invalid Excel file format") from exc


def bounded_rows(sheet):
    """Count the rectangular import area, including gaps between populated cells."""
    sheet.reset_dimensions()
    width = 0
    for count, row in enumerate(sheet.iter_rows(values_only=True), start=1):
        if count > MAX_ROWS:
            raise SpreadsheetError("Excel file exceeds the row limit.")
        width = max(width, len(row))
        if count * width > MAX_CELLS:
            raise SpreadsheetError("Excel file exceeds the cell limit.")
        yield row
