import csv
import itertools
import json
import math
import os
from io import StringIO
from typing import Any
from zipfile import is_zipfile

import pandas as pd
import structlog

from model_hub.services.file_import_limits import MAX_IMPORT_ROWS
from model_hub.utils.spreadsheet_reader import (
    SpreadsheetError,
    bounded_rows,
    open_upload_workbook,
)

logger = structlog.get_logger(__name__)

MAX_EXCEL_ROWS = 50_000
MAX_EXCEL_COLS = 500


class FileProcessingError(Exception):
    """Custom exception for file processing errors"""

    pass


def _reject_non_finite_json(token: str) -> Any:
    raise FileProcessingError(
        f"Invalid JSON format: non-finite float value ({token}) is not allowed."
    )


def _contains_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_contains_nul(k) or _contains_nul(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_nul(item) for item in value)
    return False


def _contains_non_finite(value: Any) -> bool:
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_contains_non_finite(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_contains_non_finite(item) for item in value)
    return False


def _has_unclosed_csv_quote(text: str, delimiter: str, quotechar: str = '"') -> bool:
    """Return True if RFC 4180 quote state remains open at EOF."""
    in_quotes = False
    at_field_start = True
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_quotes:
            if ch == quotechar:
                if i + 1 < n and text[i + 1] == quotechar:
                    i += 2
                    continue
                in_quotes = False
            i += 1
        else:
            if at_field_start and ch == quotechar:
                in_quotes = True
                at_field_start = False
            elif ch == delimiter or ch in ("\n", "\r"):
                at_field_start = True
            else:
                at_field_start = False
            i += 1
    return in_quotes


def _preserve_json_numeric_precision(
    frame: pd.DataFrame, records: list[dict[str, Any]]
) -> pd.DataFrame:
    """Keep sparse JSON integer columns exact after pandas type inference."""
    if not records:
        return frame

    for column in frame.columns:
        values = [record.get(column) for record in records]
        present = [value for value in values if value is not None]
        if not present or not all(
            isinstance(value, (int, float)) and not isinstance(value, bool)
            for value in present
        ):
            continue

        has_integer = any(
            isinstance(value, int) and not isinstance(value, bool) for value in present
        )
        has_float = any(
            isinstance(value, float) and not isinstance(value, bool)
            for value in present
        )
        has_missing = len(present) != len(values)
        if not has_integer or not (has_missing or has_float):
            continue

        frame[column] = pd.Series(
            [str(value) if value is not None else float("nan") for value in values],
            index=frame.index,
            dtype=object,
        )

    return frame


class FileProcessor:
    # Configuration constants
    SUPPORTED_EXTENSIONS = {".csv", ".xls", ".xlsx", ".json", ".jsonl"}

    @staticmethod
    def _deduplicate_columns(columns: list[str]) -> list[str]:
        """
        Rename duplicate column names by appending _1, _2, etc.
        E.g., ["id", "name", "id"] -> ["id", "name", "id_1"]

        Names are compared after stripping whitespace. A generated name
        never equals a name used earlier in the list or any original header,
        so ["a", "a", "a_1"] -> ["a", "a_2", "a_1"].
        """
        reserved = {col.strip() for col in columns}
        used: set[str] = set()
        next_suffix: dict[str, int] = {}
        result: list[str] = []
        for col in columns:
            name = col
            if name.strip() in used:
                suffix = next_suffix.get(col.strip(), 0)
                while True:
                    suffix += 1
                    name = f"{col}_{suffix}"
                    if name.strip() not in used and name.strip() not in reserved:
                        break
                next_suffix[col.strip()] = suffix
            used.add(name.strip())
            result.append(name)
        return result

    @staticmethod
    def process_file(file_obj: Any) -> tuple[pd.DataFrame, str | None]:
        """
        Process uploaded file and return DataFrame or error message.

        Args:
            file_obj: File object to process


        Returns:
            Tuple[pd.DataFrame, Optional[str]]: (DataFrame, error_message)
            If successful, error_message will be None
            If failed, DataFrame will be None and error_message will contain the error
        """
        try:
            # Get file extension
            file_name = getattr(file_obj, "name", None)
            if not file_name:
                raise FileProcessingError("File object must have a 'name' attribute")
            file_extension = os.path.splitext(file_name.lower())[1]
            if file_extension not in FileProcessor.SUPPORTED_EXTENSIONS:
                raise FileProcessingError("Unsupported file format")

            # Process file based on extension
            data = FileProcessor._read_file(file_obj, file_extension)

            # Validate DataFrame
            error_msg = FileProcessor._validate_dataframe(data)
            if error_msg:
                raise FileProcessingError(error_msg)

            return data, None

        except SpreadsheetError as exc:
            return None, exc.public_message
        except FileProcessingError as e:
            logger.warning(f"File processing error: {str(e)}")
            return None, str(e)
        except Exception:
            logger.exception("Unexpected error while processing file")
            return None, "An unexpected error occurred while processing the file"

    @staticmethod
    def _read_file(file_obj: Any, file_extension: str) -> pd.DataFrame:
        """Read file based on extension and return DataFrame"""
        file_obj.seek(0)  # Reset file pointer

        if file_extension == ".csv":
            return FileProcessor._read_csv_file(file_obj)
        elif file_extension in (".xls", ".xlsx"):
            return FileProcessor._read_excel_file(file_obj, file_extension)
        elif file_extension == ".json":
            return FileProcessor._read_json_file(file_obj)
        elif file_extension == ".jsonl":
            return FileProcessor._read_json_file(file_obj, lines=True)

        raise FileProcessingError("Unsupported file format")

    @staticmethod
    def _normalize_smart_quotes(text: str) -> str:
        return (
            text.replace("\u201c", '"')
            .replace("\u201d", '"')
            .replace("\u201e", '"')
            .replace("\u201f", '"')
        )

    @staticmethod
    def _try_parse_csv_text(
        text: str, fallback_delimiters: list[str]
    ) -> tuple[pd.DataFrame | None, int, int, bool]:
        """Attempt to parse CSV text.

        Returns ``(df, col_count, max_row_count, saw_wider_inconsistent)``:

        * ``df`` / ``col_count`` — the widest consistent parse found, if any.
          Widest wins rather than first-consistent: a delimiter absent from
          the file produces "1 column per line" rows that look consistent but
          collapse every real column into a single string.
        * ``max_row_count`` — the most rows any delimiter attempt produced;
          used by the caller to distinguish header-only files from
          inconsistent ones.
        * ``saw_wider_inconsistent`` — True when some delimiter produced a
          multi-column header whose data rows had mismatched counts. The
          caller uses it to reject a degenerate 1-column "success" on a file
          that clearly meant to be multi-column.
        """
        sample = text[:4096]
        try:
            # Restrict Sniffer to real CSV delimiters; otherwise it will
            # happily pick a letter (e.g. 'n' from "first_name") whenever
            # that character happens to split rows into equal counts.
            delimiter = (
                csv.Sniffer()
                .sniff(sample, delimiters="".join(fallback_delimiters))
                .delimiter
            )
        except csv.Error:
            delimiter = None

        delimiters_to_try = [delimiter] if delimiter else []
        for d in fallback_delimiters:
            if d not in delimiters_to_try:
                delimiters_to_try.append(d)

        try:
            exotic = csv.Sniffer().sniff(sample).delimiter
            if (
                exotic
                and not exotic.isalnum()
                # csv.reader raises ValueError for these, they can never be
                # real delimiters.
                and exotic not in '"\r\n'
                and exotic not in delimiters_to_try
            ):
                delimiters_to_try.append(exotic)
        except csv.Error:
            pass

        best_df: pd.DataFrame | None = None
        best_cols = 0
        max_row_count = 0
        saw_wider_inconsistent = False
        saw_unclosed_quote = False
        for delim in delimiters_to_try:
            if _has_unclosed_csv_quote(text, delim):
                saw_unclosed_quote = True
                continue
            try:
                rows = list(
                    itertools.islice(
                        csv.reader(
                            StringIO(text),
                            delimiter=delim,
                            quotechar='"',
                            strict=True,
                        ),
                        MAX_IMPORT_ROWS + 2,
                    )
                )
            except (csv.Error, ValueError):
                # ValueError: csv.reader rejects the delimiter char itself
                # (e.g. a quote or newline) — skip it, never abort the whole
                # candidate parse.
                continue
            if len(rows) > MAX_IMPORT_ROWS + 1:
                raise FileProcessingError(
                    f"File import exceeds {MAX_IMPORT_ROWS:,} rows. "
                    "Split the file into smaller imports."
                )
            max_row_count = max(max_row_count, len(rows))
            if not rows or len(rows) < 2:
                continue
            header = rows[0]
            expected_cols = len(header)
            if any(len(r) != expected_cols for r in rows[1:]):
                # Flag only when the delimiter actually appears in the *data*
                # (some mismatching row splits into >1 column). A header-only
                # split — e.g. a single-column file whose header contains an
                # unquoted comma ("first,second\nhello\nworld") — is
                # single-column intent, not a ragged multi-column file, and
                # must keep parsing as one column (dev parity).
                if expected_cols > 1 and any(len(r) > 1 for r in rows[1:]):
                    saw_wider_inconsistent = True
                continue
            if expected_cols <= best_cols:
                continue
            header = FileProcessor._deduplicate_columns(header)
            df = pd.DataFrame(rows[1:], columns=header)
            df.reset_index(drop=True, inplace=True)
            best_df = df
            best_cols = expected_cols

        if saw_unclosed_quote and (best_df is None or best_cols <= 1):
            raise FileProcessingError("Malformed CSV: unclosed quote detected.")

        return best_df, best_cols, max_row_count, saw_wider_inconsistent

    @staticmethod
    def _read_csv_file(file_obj: Any) -> pd.DataFrame:
        encodings = ["utf-8-sig", "utf-8", "latin1", "cp1252", "iso-8859-1"]
        fallback_delimiters = [",", "\t", ";", "|"]

        for encoding in encodings:
            try:
                file_obj.seek(0)
                raw_data = file_obj.read()
                if isinstance(raw_data, bytes):
                    raw_data = raw_data.decode(encoding)
                elif isinstance(raw_data, str) and raw_data.startswith("\ufeff"):
                    raw_data = raw_data.lstrip("\ufeff")

                if "\x00" in raw_data:
                    raise FileProcessingError(
                        "File contains invalid NUL (\\x00) characters."
                    )
                if not raw_data.strip():
                    raise FileProcessingError("The file contains no data")

                candidates = [raw_data]
                normalized = FileProcessor._normalize_smart_quotes(raw_data)
                if normalized != raw_data:
                    candidates.append(normalized)

                best_df: pd.DataFrame | None = None
                best_cols = 0
                max_row_count = 0
                saw_wider_inconsistent = False
                for candidate in candidates:
                    df, cols, rows_seen, saw_wider = FileProcessor._try_parse_csv_text(
                        candidate, fallback_delimiters
                    )
                    if df is not None and cols > best_cols:
                        best_df = df
                        best_cols = cols
                    max_row_count = max(max_row_count, rows_seen)
                    saw_wider_inconsistent = saw_wider_inconsistent or saw_wider

                # A 1-column "success" on a file where some delimiter split
                # the header into multiple columns is almost certainly a
                # malformed multi-column file (e.g. rows with extra/missing
                # cells), not a genuine single-column dataset. Surface the
                # data-quality error instead of silently importing every line
                # as one string.
                if best_df is not None and not (
                    best_cols == 1 and saw_wider_inconsistent
                ):
                    return best_df

                if max_row_count == 0:
                    raise FileProcessingError("The file contains no data")
                if max_row_count == 1:
                    raise FileProcessingError(
                        "The file contains only a header row with no data."
                    )
                raise FileProcessingError(
                    "Unable to detect delimiter correctly; rows have inconsistent column counts."
                )
            except UnicodeDecodeError:
                continue
            except FileProcessingError:
                raise
            except Exception as e:
                logger.warning(f"Error reading CSV with encoding {encoding}: {str(e)}")
                continue

        raise FileProcessingError(
            "Unable to read CSV file with any supported encoding or delimiter."
        )

    @staticmethod
    def _read_excel_file(file_obj: Any, extension: str) -> pd.DataFrame:
        if extension == ".xls" and not is_zipfile(file_obj):
            try:
                file_obj.seek(0)
                df = pd.read_excel(file_obj, engine="xlrd")
            except Exception as exc:
                raise SpreadsheetError("Invalid Excel file format") from exc
        else:
            with open_upload_workbook(file_obj) as workbook:
                # Validate the sheet before pandas pads rows and infers column types.
                for _ in bounded_rows(workbook.worksheets[0]):
                    pass
                df = pd.read_excel(workbook, engine="openpyxl")
        df.columns = FileProcessor._deduplicate_columns(
            [str(c).lstrip("\ufeff") for c in df.columns]
        )
        return df

    @staticmethod
    def _read_json_file(file_obj: Any, lines: bool = False) -> pd.DataFrame:
        """Read JSON/JSONL file strictly (BOM-safe, rejecting NUL bytes and NaN/Infinity)."""
        file_type = "JSONL" if lines else "JSON"
        try:
            file_obj.seek(0)
            raw_data = file_obj.read()
            if isinstance(raw_data, bytes):
                raw_text = raw_data.decode("utf-8-sig")
            else:
                raw_text = str(raw_data).lstrip("\ufeff")

            if "\x00" in raw_text:
                raise FileProcessingError(
                    "File contains invalid NUL (\\x00) characters."
                )
            if not raw_text.strip():
                raise FileProcessingError("The file contains no data")

            def _finalize_json_frame(frame: pd.DataFrame) -> pd.DataFrame:
                frame.columns = FileProcessor._deduplicate_columns(
                    [str(c).lstrip("\ufeff") for c in frame.columns]
                )
                return frame

            if lines:
                records: list[dict[str, Any]] = []
                for line_no, raw_line in enumerate(raw_text.splitlines(), start=1):
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    if len(records) >= MAX_IMPORT_ROWS:
                        raise FileProcessingError(
                            f"File import exceeds {MAX_IMPORT_ROWS:,} rows. "
                            "Split the file into smaller imports."
                        )
                    record = json.loads(
                        stripped, parse_constant=_reject_non_finite_json
                    )
                    if _contains_nul(record):
                        raise FileProcessingError(
                            f"Invalid JSONL at line {line_no}: contains NUL (\\x00) characters."
                        )
                    if not isinstance(record, dict):
                        raise FileProcessingError(
                            f"Invalid JSONL format: line {line_no} must be a JSON object."
                        )
                    records.append(record)
                if not records:
                    raise FileProcessingError("The file contains no data")
                return _finalize_json_frame(
                    _preserve_json_numeric_precision(pd.DataFrame(records), records)
                )

            data = json.loads(raw_text, parse_constant=_reject_non_finite_json)
            if _contains_nul(data):
                raise FileProcessingError(
                    "File contains invalid NUL (\\x00) characters."
                )
            if isinstance(data, list):
                if not data:
                    raise FileProcessingError("The file contains no data")
                if len(data) > MAX_IMPORT_ROWS:
                    raise FileProcessingError(
                        f"File import exceeds {MAX_IMPORT_ROWS:,} rows. "
                        "Split the file into smaller imports."
                    )
                if all(isinstance(item, dict) for item in data):
                    records = data
                    return _finalize_json_frame(
                        _preserve_json_numeric_precision(pd.DataFrame(records), records)
                    )
                return _finalize_json_frame(
                    pd.read_json(
                        StringIO(raw_text),
                        lines=False,
                        dtype=False,
                        convert_dates=False,
                    )
                )
            if isinstance(data, dict):
                if not data:
                    raise FileProcessingError("The file contains no data")
                # Column-oriented dict of equal-length lists/dicts preserves
                # pandas orientation; single-record dicts with mixed types fall
                # back cleanly to a 1-row DataFrame.
                try:
                    frame = pd.read_json(
                        StringIO(raw_text),
                        lines=False,
                        dtype=False,
                        convert_dates=False,
                    )
                    if all(isinstance(value, list) for value in data.values()):
                        lengths = {len(value) for value in data.values()}
                        if len(lengths) == 1:
                            records = [
                                {
                                    column: values[row_index]
                                    for column, values in data.items()
                                }
                                for row_index in range(next(iter(lengths)))
                            ]
                            return _finalize_json_frame(
                                _preserve_json_numeric_precision(frame, records)
                            )
                    return _finalize_json_frame(frame)
                except ValueError as orient_err:
                    if "All arrays must be of the same length" in str(
                        orient_err
                    ) or "If using all scalar values" in str(orient_err):
                        return _finalize_json_frame(pd.DataFrame([data]))
                    raise
            raise FileProcessingError(
                f"Invalid {file_type} format: expected a JSON object or array."
            )
        except FileProcessingError:
            raise
        except (ValueError, UnicodeDecodeError) as e:
            error_msg = str(e)
            logger.warning(f"Error reading JSON file: {error_msg}")
            raise FileProcessingError(f"Invalid {file_type} format: {error_msg}") from e

    @staticmethod
    def _validate_dataframe(df: pd.DataFrame) -> str | None:
        """
        Validate DataFrame and return error message if invalid.
        Returns None if valid.
        """
        if df.empty:
            return "The file contains no data"

        for col in df.columns:
            if "\x00" in str(col):
                return "File contains invalid NUL (\\x00) characters."
        for col in df.columns:
            series = df[col]
            if series.dtype == object:
                for val in series:
                    if _contains_nul(val):
                        return "File contains invalid NUL (\\x00) characters."
                    if isinstance(val, (dict, list)) and _contains_non_finite(val):
                        return "File contains non-finite float values (NaN/Infinity)."

        return None
