"""Upload preview transforms shared by admission and asynchronous publication.

The transform contract is independent of Django/pandas so callers can validate
options and records without booting the application. Reader imports stay lazy.
"""

import csv
import json
import re
from typing import Any

OPTIONS_KEY = "file_import_options"
MAX_SAFE_INTEGER = 2**53 - 1
_JS_SPACE = "".join(
    map(
        chr,
        (
            *(0x09, 0x0A, 0x0B, 0x0C, 0x0D, 0x20, 0xA0, 0x1680),
            *range(0x2000, 0x200B),
            *(0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF),
        ),
    )
)
_ARRAY_INDEX = re.compile(r"(?:0|[1-9][0-9]*)\Z")


def validate_import_options(value):
    """Return both explicit booleans; never coerce or mutate caller input."""
    if not isinstance(value, dict):
        raise ValueError("import_options must be a JSON object.")
    if set(value) - {"flatten", "parse_json"}:
        raise ValueError("import_options accepts only flatten and parse_json.")
    options = {name: value.get(name, False) for name in ("flatten", "parse_json")}
    if any(type(flag) is not bool for flag in options.values()):
        raise ValueError("flatten and parse_json must be booleans.")
    return options


def _keys(record):
    """JavaScript Object.keys: array indexes first, then insertion order."""
    indexes = {
        key
        for key in record
        if len(key) <= 10 and _ARRAY_INDEX.fullmatch(key) and int(key) <= 2**32 - 2
    }
    return sorted(indexes, key=int) + [key for key in record if key not in indexes]


class _UnsafeInteger(str):
    """Delay integer refusal until the entire cell is valid container JSON."""


def _parse_int(literal):
    if len(literal.lstrip("-")) <= 16:
        value = int(literal)
        if abs(value) <= MAX_SAFE_INTEGER:
            return value
    return _UnsafeInteger(literal)


def _refuse_constant(name):
    raise ValueError(f"{name} is not valid JSON")


def _read_json_cell(value):
    if not isinstance(value, str):
        return value
    text = value.strip(_JS_SPACE)
    if not text.startswith(("{", "[")):
        return value
    try:
        decoded = json.loads(
            text, parse_int=_parse_int, parse_constant=_refuse_constant
        )
    except (ValueError, RecursionError):
        return value  # Invalid JSON remains text, as in the preview.
    pending = [decoded]
    while pending:
        item = pending.pop()
        if isinstance(item, _UnsafeInteger):
            raise ValueError(
                "A whole number in a JSON cell can't be imported exactly. "
                f"Whole numbers must be between -{MAX_SAFE_INTEGER} and "
                f"{MAX_SAFE_INTEGER}; put it in quotes to import it as text."
            )
        if isinstance(item, dict):
            pending.extend(item.values())
        elif isinstance(item, list):
            pending.extend(item)
    return decoded


def _flatten_record(record):
    # Root wrappers do not become columns. The independent flatten bound is
    # three levels; lists and empty objects remain cell values.
    while len(record) == 1:
        value = next(iter(record.values()))
        if not isinstance(value, dict):
            break
        record = value
    result = {}

    def walk(obj, prefix, level):
        for name in _keys(obj):
            value = obj[name]
            key = f"{prefix}.{name}" if prefix else name
            if isinstance(value, dict) and value and level < 3:
                walk(value, key, level + 1)
            elif key != "__proto__":
                # Assignment to this key on the preview's plain output object
                # does not create an enumerable own property.
                result[key] = value

    walk(record, "", 1)
    return {key: result[key] for key in _keys(result)}


def transform_records(records, import_options):
    """Parse top-level container strings, then unwrap/flatten, without mutation."""
    options = validate_import_options(import_options)
    transformed = []
    for source in records:
        if not isinstance(source, dict):
            continue
        # Both transforms only read nested values. Copy the outer mapping without
        # recursively traversing wrappers that flattening will discard.
        record = dict(source)
        if options["parse_json"]:
            record = {key: _read_json_cell(record[key]) for key in _keys(record)}
        if options["flatten"]:
            record = _flatten_record(record)
        transformed.append(record)
    return transformed


def _csv_records(text, delimiter):
    """The preview's CSV cells, including quoted newlines and blank-line skips."""
    rows = []
    cells = []
    value: list[str] = []
    quoted = False
    any_field = False

    def end_record():
        nonlocal cells, value, any_field
        cells.append("".join(value))
        if any_field or len(cells) > 1 or cells[0].strip(_JS_SPACE):
            rows.append(cells)
        cells, value, any_field = [], [], False

    index = 0
    while index < len(text):
        char = text[index]
        if quoted:
            if char == '"' and text[index + 1 : index + 2] == '"':
                value.append('"')
                index += 1
            elif char == '"':
                quoted = False
            else:
                value.append(char)
        elif char == '"':
            quoted, any_field = True, True
        elif char == delimiter:
            cells.append("".join(value))
            value, any_field = [], True
        elif char in "\r\n":
            if char == "\r" and text[index + 1 : index + 2] == "\n":
                index += 1
            end_record()
        else:
            value.append(char)
        index += 1
    if value or cells or any_field:
        end_record()
    return rows


def read_csv_import(file_obj, import_options):
    """Use the preview's supported separators and raw-before-smart-quote order."""
    from model_hub.services.file_import_json import JsonImportError, records_to_import
    from model_hub.utils.csv_text import csv_text

    options = validate_import_options(import_options)
    file_obj.seek(0)
    raw = file_obj.read()
    text = csv_text(raw) if isinstance(raw, bytes) else raw
    normalized = re.sub("[“”„‟]", '"', text)
    candidates = [text] if normalized == text else [text, normalized]
    best: list[dict[str, Any]] = []
    saw_ragged_columns = False
    for candidate in candidates:
        try:
            preferred = (
                csv.Sniffer().sniff(candidate[:4096], delimiters=",\t;|").delimiter
            )
        except csv.Error:
            preferred = None
        delimiters = dict.fromkeys([preferred, ",", "\t", ";", "|"])
        for delimiter in delimiters:
            if delimiter is None:
                continue
            rows = _csv_records(candidate, delimiter)
            if len(rows) < 2:
                continue
            width = len(rows[0])
            if any(len(row) != width for row in rows[1:]):
                if width > 1 and any(len(row) > 1 for row in rows[1:]):
                    saw_ragged_columns = True
                continue
            if not best or width > len(best[0]):
                best = rows
    if not best or (len(best[0]) == 1 and saw_ragged_columns):
        raise JsonImportError(
            "CSV rows have inconsistent column counts or contain no data. "
            "Correct the file and upload it again; no rows will be imported."
        )
    header = [name.strip(_JS_SPACE) for name in best[0]]
    if len(set(header)) != len(header):
        raise JsonImportError("Column names must be unique after trimming whitespace.")
    records = [dict(zip(header, row, strict=True)) for row in best[1:]]
    return records_to_import(
        transform_records(records, options),
        columns=None if options["flatten"] else header,
    )
