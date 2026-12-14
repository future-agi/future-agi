"""
Ground truth file parser — handles CSV, Excel (XLS/XLSX), and JSON uploads.
"""

import csv
import io
import json
from itertools import zip_longest

import structlog

from model_hub.services.file_import_limits import MAX_GROUND_TRUTH_FILE_BYTES
from model_hub.utils.spreadsheet_reader import bounded_rows, open_upload_workbook

logger = structlog.get_logger(__name__)

MAX_FILE_SIZE_BYTES = MAX_GROUND_TRUTH_FILE_BYTES  # 50 MB


def parse_ground_truth_file(file_obj, file_name: str) -> tuple[list[str], list[dict]]:
    """
    Parse an uploaded file into columns and row data.

    Args:
        file_obj: Django UploadedFile or file-like object
        file_name: Original file name (used to determine format)

    Returns:
        (columns, data) — list of column names and list of row dicts

    Raises:
        ValueError: If file format is unsupported, file is empty, or parsing fails
    """
    ext = file_name.rsplit(".", 1)[-1].lower() if "." in file_name else ""

    if ext == "json":
        return _parse_json(file_obj)
    elif ext == "csv":
        return _parse_csv(file_obj)
    elif ext in ("xls", "xlsx"):
        return _parse_excel(file_obj)
    else:
        raise ValueError(
            f"Unsupported file type: '.{ext}'. Supported: CSV, XLS, XLSX, JSON."
        )


def _parse_csv(file_obj) -> tuple[list[str], list[dict]]:
    content = file_obj.read()
    if isinstance(content, bytes):
        content = content.decode("utf-8-sig")  # Handle BOM

    reader = csv.DictReader(io.StringIO(content))
    columns = reader.fieldnames
    if not columns:
        raise ValueError("CSV file has no headers.")

    columns = [c.lstrip("\ufeff").strip() for c in columns]
    data = []
    for row in reader:
        cleaned = {k.lstrip("\ufeff").strip(): v for k, v in row.items() if k}
        data.append(cleaned)

    if not data:
        raise ValueError("CSV file has headers but no data rows.")

    return columns, data


def _parse_json(file_obj) -> tuple[list[str], list[dict]]:
    content = file_obj.read()
    if isinstance(content, bytes):
        content = content.decode("utf-8")

    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON: {e}")  # noqa: B904

    if isinstance(parsed, list):
        if not parsed:
            raise ValueError("JSON array is empty.")
        if not isinstance(parsed[0], dict):
            raise ValueError("JSON array must contain objects (dicts), not primitives.")
        columns = list(parsed[0].keys())
        return columns, parsed

    if isinstance(parsed, dict):
        # Support {"columns": [...], "data": [...]} format
        if "columns" in parsed and "data" in parsed:
            return parsed["columns"], parsed["data"]
        # Single object — wrap in list
        columns = list(parsed.keys())
        return columns, [parsed]

    raise ValueError("JSON must be an array of objects or {columns, data} dict.")


def _parse_excel(file_obj) -> tuple[list[str], list[dict]]:
    with open_upload_workbook(file_obj) as workbook:
        rows = list(bounded_rows(workbook.active))

    if not rows:
        raise ValueError("Excel file is empty.")

    if len(rows) < 2:
        raise ValueError("Excel file has headers but no data rows.")

    width = max(map(len, rows))
    named = {i: str(c).strip() for i, c in enumerate(rows[0]) if c is not None}
    reserved = set(named.values())
    if len(reserved) != len(named):
        raise ValueError("Excel file has duplicate column names.")

    columns = []
    for i in range(width):
        if i in named:
            columns.append(named[i])
            continue
        name = f"column_{i}"
        suffix = 1
        while name in reserved:
            name = f"column_{i}_{suffix}"
            suffix += 1
        reserved.add(name)
        columns.append(name)

    data = []
    for row in rows[1:]:
        row_dict = {}
        for col_name, value in zip_longest(columns, row):
            # Convert Excel types to JSON-safe values
            if value is None:
                row_dict[col_name] = ""
            else:
                row_dict[col_name] = (
                    str(value) if not isinstance(value, (int, float, bool)) else value
                )
        data.append(row_dict)

    return columns, data
