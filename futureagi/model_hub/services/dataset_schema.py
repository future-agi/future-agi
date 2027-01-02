"""Bounded, local-only row-schema validation before immediate dataset writes."""

import json
import math
import re
from decimal import Decimal, InvalidOperation

from jsonschema import Draft202012Validator, SchemaError
from rest_framework.exceptions import ValidationError

from model_hub.models.choices import (
    BooleanChoices,
    SourceChoices,
    determine_data_type,
)
from model_hub.models.develop_dataset import Cell, Column, Dataset, Row
from model_hub.services.file_import_limits import MAX_JSON_CELL_DEPTH
from model_hub.utils.image_utils import parse_image_urls
from tfc.utils.general_methods import GeneralMethods

SCHEMA_KEYS = {
    "type",
    "properties",
    "required",
    "items",
    "enum",
    "minItems",
    "additionalProperties",
    "title",
    "description",
    "$schema",
}
JSON_TYPES = {"json", "array", "conversation", "checks", "trace", "images"}
EXCLUDED_SOURCES = [
    SourceChoices.EXPERIMENT.value,
    SourceChoices.EXPERIMENT_EVALUATION.value,
    SourceChoices.EXPERIMENT_EVALUATION_TAGS.value,
    SourceChoices.EVALUATION.value,
    SourceChoices.EVALUATION_TAGS.value,
    SourceChoices.EVALUATION_REASON.value,
    SourceChoices.ANNOTATION_LABEL.value,
]
# One JSON string (skipped whole, escapes included) or one bracket.
_JSON_NESTING_TOKEN = re.compile(r'"[^"\\]*(?:\\.[^"\\]*)*"?|[\[\]{}]', re.DOTALL)
MAX_CHECKED_ROWS = 50_000
# The words of the schema drawer's preview (schemaValidate.js TYPE_LABEL).
_TYPE_WORDS = {
    "object": "an object",
    "array": "a list",
    "string": "text",
    "number": "a number",
    "integer": "a whole number",
    "boolean": "true or false",
    "null": "empty",
}


class SchemaMismatch(ValidationError):
    """A row or cell that a dataset set to reject does not accept."""

    default_code = "schema_mismatch"


def validate_definition(schema):
    """Reject unsupported keywords rather than silently ignoring constraints."""
    try:
        encoded = json.dumps(schema, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValidationError("Schema must contain finite JSON values.") from None
    if len(encoded.encode()) > 65536:
        raise ValidationError("Schema exceeds 64 KiB.")
    pending = [(schema, 0)]
    nodes = 0
    while pending:
        item, depth = pending.pop()
        nodes += 1
        if nodes > 512 or depth > 12:
            raise ValidationError("Schema exceeds the nesting or field limit.")
        if not isinstance(item, dict) or set(item) - SCHEMA_KEYS:
            raise ValidationError("Unsupported schema keyword or non-object schema.")
        if item.get("additionalProperties", True) not in (True, False):
            raise ValidationError("additionalProperties must be a boolean.")
        properties = item.get("properties", {})
        if not isinstance(properties, dict):
            raise ValidationError("Schema properties must be an object.")
        pending.extend((value, depth + 1) for value in properties.values())
        if "items" in item:
            pending.append((item["items"], depth + 1))
    if schema.get("type") != "object":
        raise ValidationError("A dataset schema must have type object.")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError:
        raise ValidationError("Invalid JSON Schema definition.") from None
    return schema


def user_columns(dataset):
    return list(
        Column.no_workspace_objects.filter(
            dataset=dataset,
            deleted=False,
        ).exclude(source__in=EXCLUDED_SOURCES)
    )


def rejecting_schema(dataset):
    config = dataset.dataset_config
    schema = config.get("schema") if isinstance(config, dict) else None
    if not isinstance(schema, dict) or schema.get("enforce") != "reject":
        return None
    return validate_definition(schema.get("declared"))


def enforced_schema(dataset):
    """``(schema, {data column name: type})`` when the dataset rejects rows that
    don't match, else ``(None, None)``.

    Only the columns people, files and the API fill are judged. What a run
    writes (prompt outputs, evaluations, labels) is never checked, and a new
    row is not asked for a value that only a later run can give.
    """
    schema = rejecting_schema(dataset)
    if schema is None:
        return None, None
    columns = list(
        Column.no_workspace_objects.filter(dataset=dataset, deleted=False).only(
            "name", "data_type", "source"
        )
    )
    data = [c for c in columns if c.source == SourceChoices.OTHERS.value]
    types = {column.name: column.data_type for column in data}
    if len(types) != len(data):
        raise SchemaMismatch("Schema enforcement requires unique column names.")
    generated = {column.name for column in columns} - types.keys()
    required = [n for n in schema.get("required", []) if n not in generated]
    return {**schema, "required": required}, types


def _reject_json_constant(value):
    raise ValueError("Non-finite JSON number.")


def json_nesting_exceeds(value, limit=MAX_JSON_CELL_DEPTH):
    """Whether JSON text or a decoded value nests arrays and objects past limit.

    Iterative, so a hostile value cannot exhaust the stack the way decoding or
    schema validation would. Depth counts containers: "[]" is 1, "[[]]" is 2.
    """
    if isinstance(value, str):
        if value.count("[") + value.count("{") <= limit:
            return False
        depth = 0
        for match in _JSON_NESTING_TOKEN.finditer(value):
            token = match.group()
            if token in ("[", "{"):
                depth += 1
                if depth > limit:
                    return True
            elif token in ("]", "}"):
                depth -= 1
        return False
    pending = [(value, 1)]
    while pending:
        item, depth = pending.pop()
        if isinstance(item, (dict, list)):
            if depth > limit:
                return True
            children = item.values() if isinstance(item, dict) else item
            pending.extend((child, depth + 1) for child in children)
    return False


def is_empty_cell_value(value):
    """Only null and blank strings clear a cell; zero and false are values."""
    return value is None or (isinstance(value, str) and not value.strip())


def normalize_added_cell_value(value, data_type):
    """Encode native JSON containers for TextField storage, leaving strings intact."""
    if data_type not in ("json", "array", "images") or not isinstance(
        value, (dict, list)
    ):
        return value
    try:
        # Search reads the stored text, so other scripts stay as they are.
        text = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError, RecursionError):
        raise ValidationError(
            "JSON and array cells must contain finite JSON values."
        ) from None
    try:
        text.encode()
    except UnicodeEncodeError:
        # Half of an emoji can only be stored escaped.
        return json.dumps(value)
    return text


def imported_cell_text(value, data_type):
    """The text that a value of a parsed file is judged by and stored as."""
    if (
        data_type == "images"
        and isinstance(value, str)
        and value
        and not value.startswith("[")
    ):
        # A sheet names several images with commas; the cell holds a JSON list.
        # One address or data URI can have a comma of its own.
        parts = parse_image_urls(value)
        several = all(part.startswith(("http://", "https://")) for part in parts)
        value = parts if several else [value]
    return str(normalize_added_cell_value(value, data_type))


def integer_cell_text(value):
    """Parse a whole decimal number without a floating-point round trip."""
    from model_hub.services.dataset_validators import MAX_CELL_VALUE_LENGTH

    # JSON decoding may already have rounded a fraction to a whole float.
    # Its original digits cannot be recovered here, even for small values.
    if isinstance(value, float):
        raise ValidationError(
            "Enter a whole number as decimal text or a JSON integer token; "
            "floating-point input cannot be validated exactly."
        )
    try:
        text = str(value).strip()
        if len(text) > MAX_CELL_VALUE_LENGTH or not re.fullmatch(
            r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?",
            text,
        ):
            raise ValueError
        number = Decimal(text)
        if not number.is_finite() or number != number.to_integral_value():
            raise ValueError
        if not number:
            return "0"
        if number.adjusted() + 1 + int(number.is_signed()) > MAX_CELL_VALUE_LENGTH:
            raise ValueError
        return format(number, ".0f")
    except (InvalidOperation, ValueError, TypeError, OverflowError):
        raise ValidationError(
            "Enter a whole number within the cell length limit."
        ) from None


def typed_value(value, data_type):
    """Interpret stored text using the column type, never the schema's desired type."""
    if value is None or value == "":
        return None
    if data_type == "integer":
        return int(Decimal(integer_cell_text(value)))
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if data_type in JSON_TYPES and isinstance(value, str):
        try:
            return json.loads(value, parse_constant=_reject_json_constant)
        except (ValueError, TypeError, RecursionError):
            raise ValidationError("A JSON column contains invalid JSON.") from None
    if data_type == "float":
        try:
            number = float(value)
            if not math.isfinite(number):
                raise ValueError
            return number
        except (ValueError, TypeError, OverflowError):
            raise ValidationError(
                "A numeric column contains an invalid number."
            ) from None
    if data_type == "boolean":
        if value is True or str(value).lower() == "true":
            return True
        if value is False or str(value).lower() == "false":
            return False
    return value


def validate_rows(schema, rows, types, *, value_decoder=typed_value, numbers=None):
    """Validate rows using the caller's decoder for stored cell values.

    The error names the row, the column and the reason. ``numbers`` are the row
    numbers to name when they are not 1, 2, 3 and so on.
    """
    validator = Draft202012Validator(schema)
    for index, row in enumerate(rows):
        if index >= MAX_CHECKED_ROWS:
            raise SchemaMismatch(
                "Schema validation supports at most "
                f"{MAX_CHECKED_ROWS:,} rows per request."
            )
        number = index + 1 if numbers is None else numbers[index]
        values = {}
        for name, value in row.items():
            if types.get(name) in JSON_TYPES and json_nesting_exceeds(value):
                raise SchemaMismatch(
                    f"Row {number}, {name}: JSON is nested more than "
                    f"{MAX_JSON_CELL_DEPTH} levels deep."
                )
            try:
                values[name] = value_decoder(value, types.get(name))
            except ValidationError as error:
                raise SchemaMismatch(
                    f"Row {number}, {name}: {_sentence(error)}"
                ) from None
        missing = next(
            (n for n in schema.get("required", []) if values.get(n) in (None, "")),
            None,
        )
        if missing is not None:
            raise SchemaMismatch(f"Row {number}: {missing} is required.")
        broken = next(validator.iter_errors(values), None)
        if broken is not None:
            raise SchemaMismatch(f"Row {number}: {_broken_rule(broken)}.")


def _broken_rule(error):
    """Which column breaks the schema and why, as the schema drawer's preview
    words it. The value itself is left out: it can be long or private."""
    path, rule = list(error.absolute_path), error.validator
    wanted = "does not match the schema"
    expected = error.validator_value
    if rule == "required":
        path.append(next(name for name in expected if name not in error.instance))
        wanted = "is required"
    elif rule == "additionalProperties":
        known = error.schema.get("properties", {})
        path.append(next(name for name in error.instance if name not in known))
        wanted = "is not allowed"
    elif rule == "type":
        kinds = expected if isinstance(expected, list) else [expected]
        wanted = "must be " + " or ".join(_TYPE_WORDS.get(k, str(k)) for k in kinds)
    elif rule == "enum":
        options = [
            item if isinstance(item, str) else json.dumps(item) for item in expected
        ]
        listed = ", ".join(option[:80] for option in options[:20])
        wanted = f"must be one of {listed}" + ("…" if len(options) > 20 else "")
    elif rule == "minItems":
        wanted = f"must have at least {expected} " + (
            "item" if expected == 1 else "items"
        )
    text = "".join(
        f"[{part}]" if isinstance(part, int) else f".{part}" if index else str(part)
        for index, part in enumerate(path)
    )
    return f"{text or 'the row'} {wanted}"


def _sentence(error):
    detail = error.detail
    while isinstance(detail, (dict, list)) and detail:
        detail = next(iter(detail.values() if isinstance(detail, dict) else detail))
    return str(detail)


def _refusal(check, *args, **kwargs):
    """The 400 an endpoint returns when ``check`` finds a mismatch, else None."""
    try:
        check(*args, **kwargs)
    except ValidationError as error:
        return GeneralMethods().custom_error_response(
            400, _sentence(error), code=SchemaMismatch.default_code
        )
    return None


def check_added_rows(dataset, rows, *, new_types=None, numbers=None):
    """Raise ``SchemaMismatch`` unless the dataset accepts every new row.

    ``rows`` yields ``{column name: value as it will be stored}``; a column a
    row does not name counts as empty. ``new_types`` are the columns the same
    write creates. Nothing is read from ``rows`` when the dataset rejects none.
    """
    schema, types = enforced_schema(dataset)
    if schema is None:
        return
    types = {**(new_types or {}), **types}
    validate_rows(
        schema,
        ({name: row.get(name) for name in types} for row in rows),
        types,
        numbers=numbers,
    )


def added_row_mismatches(dataset, rows):
    """``{row index: reason}`` of the new rows the dataset does not accept, for a
    background import, which leaves those rows out and adds the others."""
    schema, types = enforced_schema(dataset)
    if schema is None:
        return {}
    found = {}
    for index, row in enumerate(rows):
        try:
            validate_rows(
                schema,
                [{name: row.get(name) for name in types}],
                types,
                numbers=[index + 1],
            )
        except SchemaMismatch as error:
            found[index] = _sentence(error)
    return found


def check_edited_cells(dataset, edits):
    """Raise ``SchemaMismatch`` unless the dataset accepts every edited cell.

    ``edits`` yields ``(row number, column name, value)``. Only the edited cell
    is judged: a row that already had other mismatches when rejecting was
    switched on can still be corrected one cell at a time.
    """
    schema, types = enforced_schema(dataset)
    if schema is None:
        return
    declared = schema.get("properties", {})
    for number, name, value in edits:
        if name not in types:
            continue  # A generated column has its own refusal.
        one_cell = {
            "type": "object",
            "properties": {name: declared[name]} if name in declared else {},
            "required": [name] if name in schema["required"] else [],
            "additionalProperties": schema.get("additionalProperties", True),
        }
        validate_rows(
            one_cell,
            [{name: _edited_value(value, types[name])}],
            types,
            numbers=[number],
        )


def _edited_value(value, data_type):
    """An edit as update_cell_value stores it, as far as a schema can tell."""
    if is_empty_cell_value(value):
        return None
    if data_type == "boolean":
        if isinstance(value, bool):
            return "true" if value else "false"
        true_options = BooleanChoices.TRUE_OPTIONS.value
        false_options = BooleanChoices.FALSE_OPTIONS.value
        if value in true_options or (
            isinstance(value, str)
            and value.strip().lower() in {str(opt).lower() for opt in true_options}
        ):
            return "true"
        if value in false_options or (
            isinstance(value, str)
            and value.strip().lower() in {str(opt).lower() for opt in false_options}
        ):
            return "false"
        return value
    if data_type == "images":
        # One image or a list of them; the stored cell is always a list.
        try:
            images = json.loads(value) if isinstance(value, str) else value
        except ValueError:
            images = value
        return json.dumps(images if isinstance(images, list) else [str(images)])
    if data_type in ("json", "array") and isinstance(value, (dict, list)):
        return normalize_added_cell_value(value, data_type)
    # An uploaded file is stored as its address.
    return value if isinstance(value, str) else str(value)


def added_rows_refusal(dataset, rows, *, numbers=None):
    """For the rows of an add-rows request, before billing and any write."""
    return _refusal(_check_requested_rows, dataset, rows, numbers)


def _check_requested_rows(dataset, rows, numbers):
    _, types = enforced_schema(dataset)
    if types is None:
        return

    def stored(cell):
        value = cell.get("value", "")
        if value is None:
            return None
        # The same text the batch writer stores.
        return str(normalize_added_cell_value(value, types.get(cell["column_name"])))

    check_added_rows(
        dataset,
        (
            {cell["column_name"]: stored(cell) for cell in row.get("cells", [])}
            for row in rows
        ),
        numbers=numbers,
    )


def imported_rows_refusal(dataset, data):
    """For a parsed file, before billing and before new columns are created."""
    return _refusal(_check_parsed_file, dataset, data)


def _check_parsed_file(dataset, data):
    _, types = enforced_schema(dataset)
    if types is None:
        return
    if data.columns.duplicated().any():
        raise SchemaMismatch("Schema enforcement requires unique column names.")
    new_types = {name: determine_data_type(data[name]) for name in data.columns}

    def stored(name, value):
        absent = isinstance(value, float) and math.isnan(value)
        if absent or is_empty_cell_value(value):
            return None
        return imported_cell_text(value, types.get(name, new_types[name]))

    check_added_rows(
        dataset,
        (
            {name: stored(name, value) for name, value in row.items()}
            for row in data.to_dict(orient="records")
        ),
        new_types=new_types,
    )


def copied_rows_refusal(dataset, rows, names):
    """For rows copied into ``dataset``. ``rows`` is their queryset and ``names``
    maps each copied source column id to its column name in ``dataset``. The
    answer names a row by its number in the dataset it is copied from."""
    return _refusal(_check_copied_rows, dataset, rows, names)


def _check_copied_rows(dataset, rows, names, new_types=None):
    if rejecting_schema(dataset) is None:
        return
    copied = list(rows.values_list("id", "order"))
    check_added_rows(
        dataset,
        _copied_values([row_id for row_id, _ in copied], names),
        new_types=new_types,
        numbers=[order + 1 for _, order in copied],
    )


def merged_rows_refusal(dataset, rows, source_columns):
    """For rows merged into ``dataset``, which takes the source's columns by
    name and type and creates the ones it lacks as text."""
    return _refusal(_check_merge, dataset, rows, source_columns)


def _check_merge(dataset, rows, source_columns):
    _, types = enforced_schema(dataset)
    if types is None:
        return
    columns = list(source_columns)
    for column in columns:
        held = types.get(column.name, column.data_type)
        if held != column.data_type:
            # A second column of that name would leave the schema ambiguous.
            raise SchemaMismatch(
                f"{column.name} is a {column.data_type} column in the source and "
                f"a {held} column in this dataset."
            )
    present = set(
        Column.no_workspace_objects.filter(dataset=dataset, deleted=False).values_list(
            "name", flat=True
        )
    )
    _check_copied_rows(
        dataset,
        rows,
        {str(column.id): column.name for column in columns},
        new_types={c.name: "text" for c in columns if c.name not in present},
    )


def _copied_values(ids, names, batch_size=1000):
    for start in range(0, len(ids), batch_size):
        chunk = ids[start : start + batch_size]
        values: dict[object, dict[str, object]] = {row_id: {} for row_id in chunk}
        for row_id, column_id, value in Cell.no_workspace_objects.filter(
            row_id__in=chunk, column_id__in=list(names), deleted=False
        ).values_list("row_id", "column_id", "value"):
            values[row_id][names[str(column_id)]] = value
        yield from (values[row_id] for row_id in chunk)


def unchecked_rows_refusal(dataset):
    """For a writer that has its rows only once it is writing them (a Hugging
    Face import, an annotation export): it names the way that is checked."""

    def check():
        if rejecting_schema(dataset) is not None:
            raise SchemaMismatch(
                "This dataset rejects rows that don't match its schema, and these "
                "rows can't be checked before they are written. Put them in a new "
                "dataset, then add them here from that dataset."
            )

    return _refusal(check)


def cell_edit_refusal(dataset_id, row_id, column, value):
    """For one edited cell, before its media is stored and the cell written."""
    dataset = (
        Dataset.no_workspace_objects.filter(pk=dataset_id)
        .only("id", "dataset_config")
        .first()
    )

    def check():
        if dataset is None or rejecting_schema(dataset) is None:
            return
        order = (
            Row.no_workspace_objects.filter(pk=row_id)
            .values_list("order", flat=True)
            .first()
        )
        check_edited_cells(dataset, [((order or 0) + 1, column.name, value)])

    return _refusal(check)
