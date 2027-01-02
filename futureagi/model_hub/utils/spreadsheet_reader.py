import os
import re
import struct
from contextlib import closing, contextmanager
from tempfile import SpooledTemporaryFile
from xml.etree.ElementTree import Element, ParseError
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile

from defusedxml.ElementTree import iterparse
from openpyxl import load_workbook
from openpyxl.xml.constants import SHEET_MAIN_NS

MAX_ZIP_PARTS = 4096
MAX_CENTRAL_DIR_BYTES = 8 * 1024 * 1024
MAX_EXPANDED_BYTES = 32 * 1024 * 1024
MAX_METADATA_BYTES = 2 * 1024 * 1024
MAX_METADATA_ELEMENTS = 50_000
MAX_ROWS = 50_000
MAX_COLUMNS = 16_384  # Excel worksheet width
MAX_ROW_ELEMENTS = 8 * MAX_COLUMNS  # Includes nested values and rich text.
MAX_CELLS = 500_000
_EXPANDED_SIZE_ERROR = "Excel file exceeds the expanded size limit."
_METADATA_ERROR = "Excel file exceeds the metadata limit."
_TOO_MANY_PARTS_ERROR = "Excel file contains too many parts."
_SHEET = f"{{{SHEET_MAIN_NS}}}worksheet"
_SHEET_DATA = f"{{{SHEET_MAIN_NS}}}sheetData"
_ROW = f"{{{SHEET_MAIN_NS}}}row"
_SHARED_STRINGS = f"{{{SHEET_MAIN_NS}}}sst"
_EOCD_SIG = b"PK\x05\x06"
_ZIP64_LOCATOR_SIG = b"PK\x06\x07"
_ZIP64_EOCD_SIG = b"PK\x06\x06"
_CELL_COL_PREFIX = re.compile(r"^[A-Za-z]+")


class SpreadsheetError(ValueError):
    def __init__(self, message: str):
        super().__init__(message)
        self.public_message = message


class SpreadsheetLimitError(SpreadsheetError):
    """Raised when a workbook exceeds a configured size, structure, row, or cell limit."""


def _column_index_from_coord(coord: str | None) -> int:
    if not coord:
        return 0
    match = _CELL_COL_PREFIX.match(coord)
    if not match:
        return 0
    col = 0
    for ch in match.group(0).upper():
        col = col * 26 + (ord(ch) - ord("A") + 1)
    return col


def _check_zip_directory_bounds(file_obj) -> None:
    """Check ZIP central directory entry count and byte size before ZipFile parses it."""
    pos = file_obj.tell()
    try:
        size = file_obj.seek(0, os.SEEK_END)
        if size < 22:
            return
        tail_size = min(size, 65_557)
        tail_start = size - tail_size
        file_obj.seek(tail_start)
        tail = file_obj.read(tail_size)
        eocd_idx = -1
        search_end = len(tail)
        while True:
            idx = tail.rfind(_EOCD_SIG, 0, search_end)
            if idx == -1:
                return
            if idx + 22 <= len(tail):
                comment_len = struct.unpack_from("<H", tail, idx + 20)[0]
                if idx + 22 + comment_len == len(tail):
                    eocd_idx = idx
                    break
            search_end = idx
        total_entries = struct.unpack_from("<H", tail, eocd_idx + 10)[0]
        cd_size = struct.unpack_from("<I", tail, eocd_idx + 12)[0]
        if total_entries == 0xFFFF or cd_size == 0xFFFFFFFF:
            eocd_abs = tail_start + eocd_idx
            if eocd_abs >= 20:
                file_obj.seek(eocd_abs - 20)
                locator = file_obj.read(20)
                if len(locator) == 20 and locator[:4] == _ZIP64_LOCATOR_SIG:
                    z64_offset = struct.unpack_from("<Q", locator, 8)[0]
                    if z64_offset + 56 <= size:
                        file_obj.seek(z64_offset)
                        z64 = file_obj.read(56)
                        if len(z64) == 56 and z64[:4] == _ZIP64_EOCD_SIG:
                            total_entries = struct.unpack_from("<Q", z64, 32)[0]
                            cd_size = struct.unpack_from("<Q", z64, 40)[0]
        if total_entries > MAX_ZIP_PARTS:
            raise SpreadsheetLimitError(_TOO_MANY_PARTS_ERROR)
        if cd_size > MAX_CENTRAL_DIR_BYTES:
            raise SpreadsheetLimitError(_EXPANDED_SIZE_ERROR)
    finally:
        file_obj.seek(pos)


def _check_part(
    stream,
    part,
    *,
    max_shared_strings_bytes: int | None = None,
    max_rows: int | None = None,
    max_cells: int | None = None,
):
    """Bound XML structures before the workbook reader materializes them."""
    row_limit = MAX_ROWS if max_rows is None else max_rows
    cell_limit = MAX_CELLS if max_cells is None else max_cells
    lower_name = part.filename.lower()
    named_xml = lower_name.endswith((".xml", ".rels"))
    sheet_path = part.filename.startswith("xl/worksheets/")
    shared_strings_path = lower_name == "xl/sharedstrings.xml"
    if (
        shared_strings_path
        and max_shared_strings_bytes is not None
        and part.file_size > max_shared_strings_bytes
    ):
        raise SpreadsheetLimitError(_EXPANDED_SIZE_ERROR)
    oversized = part.file_size > MAX_METADATA_BYTES
    if named_xml and oversized and not sheet_path and not shared_strings_path:
        raise SpreadsheetLimitError(_METADATA_ERROR)

    stack: list[Element] = []
    root = None
    in_row = False
    rows = cells = row_cells = row_elements = metadata_elements = metadata_bytes = 0
    try:
        for event, element in iterparse(stream, ("start", "end"), forbid_dtd=True):
            if event == "end":
                is_shared_strings = shared_strings_path and root == _SHARED_STRINGS
                if not in_row and not is_shared_strings:
                    if element.text:
                        metadata_bytes += len(element.text.encode("utf-8"))
                    if element.tail:
                        metadata_bytes += len(element.tail.encode("utf-8"))
                    if metadata_bytes > MAX_METADATA_BYTES:
                        raise SpreadsheetLimitError(_METADATA_ERROR)
                if in_row and len(stack) == 3:
                    in_row = False
                stack.pop()
                if stack:
                    stack[-1].remove(element)
                element.clear()
                continue

            if not stack:
                root = element.tag
                is_sheet_root = sheet_path and root == _SHEET
                is_sst_root = shared_strings_path and root == _SHARED_STRINGS
                if oversized and not (is_sheet_root or is_sst_root):
                    raise SpreadsheetLimitError(_METADATA_ERROR)
            if len(stack) >= 128:
                raise SpreadsheetLimitError(_METADATA_ERROR)
            if (
                root == _SHEET
                and len(stack) == 2
                and stack[-1].tag == _SHEET_DATA
                and element.tag == _ROW
            ):
                in_row = True
                rows += 1
                if rows > row_limit:
                    raise SpreadsheetLimitError("Excel file exceeds the row limit.")
                row_cells = row_elements = 0
            elif in_row:
                row_elements += 1
                if row_elements > MAX_ROW_ELEMENTS:
                    raise SpreadsheetLimitError(_METADATA_ERROR)
                # Each direct child occupies a cell, even without a coordinate.
                if len(stack) == 3:
                    cells += 1
                    row_cells += 1
                    col_idx = _column_index_from_coord(element.attrib.get("r"))
                    if (
                        cells > cell_limit
                        or row_cells > MAX_COLUMNS
                        or col_idx > MAX_COLUMNS
                    ):
                        raise SpreadsheetLimitError(
                            "Excel file exceeds the cell limit."
                        )
            elif not (shared_strings_path and root == _SHARED_STRINGS):
                # Includes styles and all non-row sheet metadata sections.
                metadata_elements += 1
                if metadata_elements > MAX_METADATA_ELEMENTS:
                    raise SpreadsheetLimitError(_METADATA_ERROR)
                metadata_bytes += len(element.tag.rsplit("}", 1)[-1].encode("utf-8"))
                for attr_k, attr_v in element.attrib.items():
                    metadata_bytes += len(attr_k.encode("utf-8")) + len(
                        attr_v.encode("utf-8")
                    )
                if metadata_bytes > MAX_METADATA_BYTES:
                    raise SpreadsheetLimitError(_METADATA_ERROR)
            stack.append(element)
    except ParseError:
        # Packages may also contain binary parts such as thumbnails.
        if root is not None or named_xml:
            raise


@contextmanager
def open_upload_workbook(
    file_obj,
    *,
    max_expanded_bytes: int | None = None,
    max_shared_strings_bytes: int | None = None,
    max_rows: int | None = None,
    max_cells: int | None = None,
):
    """Bound every workbook part, including metadata read before the first row."""
    expanded_limit = (
        MAX_EXPANDED_BYTES if max_expanded_bytes is None else max_expanded_bytes
    )
    try:
        _check_zip_directory_bounds(file_obj)
        with SpooledTemporaryFile(max_size=1024 * 1024) as checked:
            with ZipFile(file_obj) as source, ZipFile(checked, "w") as target:
                parts = source.infolist()
                if len(parts) > MAX_ZIP_PARTS:
                    raise SpreadsheetLimitError(_TOO_MANY_PARTS_ERROR)
                if sum(part.file_size for part in parts) > expanded_limit:
                    raise SpreadsheetLimitError(_EXPANDED_SIZE_ERROR)
                # Read in bounded chunks; give the XML reader only stored members
                # whose sizes were measured while copying, not supplied by the upload.
                remaining = expanded_limit
                for part in parts:
                    if part.compress_type not in (ZIP_STORED, ZIP_DEFLATED):
                        raise SpreadsheetError("Unsupported Excel file compression.")
                    is_shared_strings = part.filename.lower() == "xl/sharedstrings.xml"
                    if (
                        is_shared_strings
                        and max_shared_strings_bytes is not None
                        and part.file_size > max_shared_strings_bytes
                    ):
                        raise SpreadsheetLimitError(_EXPANDED_SIZE_ERROR)
                    part_bytes = 0
                    with (
                        source.open(part) as src,
                        target.open(part.filename, "w") as dst,
                    ):
                        while chunk := src.read(64 * 1024):
                            remaining -= len(chunk)
                            part_bytes += len(chunk)
                            if remaining < 0 or (
                                is_shared_strings
                                and max_shared_strings_bytes is not None
                                and part_bytes > max_shared_strings_bytes
                            ):
                                raise SpreadsheetLimitError(_EXPANDED_SIZE_ERROR)
                            dst.write(chunk)
            with ZipFile(checked) as archive:
                for part in archive.infolist():
                    with archive.open(part) as stream:
                        _check_part(
                            stream,
                            part,
                            max_shared_strings_bytes=max_shared_strings_bytes,
                            max_rows=max_rows,
                            max_cells=max_cells,
                        )
            checked.seek(0)
            with closing(
                load_workbook(checked, read_only=True, data_only=True, keep_links=False)
            ) as workbook:
                yield workbook
    except (SpreadsheetError, OSError):
        raise
    except Exception as exc:
        raise SpreadsheetError("Invalid Excel file format") from exc


def bounded_rows(
    sheet,
    *,
    max_rows: int | None = None,
    max_cells: int | None = None,
):
    """Count the rectangular import area, including gaps between populated cells."""
    row_limit = MAX_ROWS if max_rows is None else max_rows
    cell_limit = MAX_CELLS if max_cells is None else max_cells
    sheet.reset_dimensions()
    width = 0
    for count, row in enumerate(sheet.iter_rows(values_only=True), start=1):
        if count > row_limit:
            raise SpreadsheetLimitError("Excel file exceeds the row limit.")
        width = max(width, len(row))
        if width > MAX_COLUMNS or count * width > cell_limit:
            raise SpreadsheetLimitError("Excel file exceeds the cell limit.")
        yield row
