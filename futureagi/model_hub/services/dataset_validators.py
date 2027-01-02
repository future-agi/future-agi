"""Shared validation logic for dataset operations — used by views and ai_tools."""

import json
import math
from datetime import datetime

import structlog

from model_hub.constants import MAX_FILE_SIZE_BYTES  # noqa: F401
from model_hub.utils.json_path_resolver import parse_json_safely

logger = structlog.get_logger(__name__)

# --- Constants ---

NON_EDITABLE_SOURCE_TYPES = [
    "run_prompt",
    "evaluation",
    "optimization",
    "optimisation",
    "optimisation_evaluation",
    "annotation_label",
    "retrieval",
    "vector_db",
    "extracted_entities",
    "extracted_json",
    "python_code",
    "classification",
    "api_call",
    "conditional",
    "evaluation_reason",
    "experiment",
    "experiment_evaluation",
    "expression",
]

MAX_CELL_VALUE_LENGTH = 100_000
MAX_EMPTY_ROWS_PER_REQUEST = 100
MAX_PAGE_SIZE = 500
MAX_DUPLICATE_COPIES = 100


# --- Validation functions ---


def validate_and_convert_cell_value(value, data_type):
    """Validate and convert a cell value based on column data type.

    Returns (converted_value, error_message). error_message is None on success.
    """
    from model_hub.models.choices import (
        BooleanChoices,
        DataTypeChoices,
        DateTimeFormatChoices,
    )

    # Handle empty values for all types (preserve falsy values like 0, 0.0, False, [], {})
    if value is None or (isinstance(value, str) and value.strip() == ""):
        return None, None

    # Max length check
    if isinstance(value, str) and len(value) > MAX_CELL_VALUE_LENGTH:
        return (
            None,
            f"Value exceeds maximum length of {MAX_CELL_VALUE_LENGTH} characters",
        )

    if data_type == DataTypeChoices.TEXT.value:
        text_val = str(value)
        if len(text_val) > MAX_CELL_VALUE_LENGTH:
            return (
                None,
                f"Value exceeds maximum length of {MAX_CELL_VALUE_LENGTH} characters",
            )
        return text_val, None

    if data_type == DataTypeChoices.BOOLEAN.value:
        if isinstance(value, bool):
            return ("true" if value else "false"), None
        true_options = BooleanChoices.TRUE_OPTIONS.value
        false_options = BooleanChoices.FALSE_OPTIONS.value
        true_lower = {str(opt).lower() for opt in true_options}
        false_lower = {str(opt).lower() for opt in false_options}
        if value in true_options or (
            isinstance(value, str) and value.strip().lower() in true_lower
        ):
            return "true", None
        if value in false_options or (
            isinstance(value, str) and value.strip().lower() in false_lower
        ):
            return "false", None
        allowed = true_options + false_options
        return None, f"Invalid boolean value. Allowed: {allowed}"

    if data_type == DataTypeChoices.INTEGER.value:
        if isinstance(value, bool):
            return None, "Invalid integer value"
        if isinstance(value, int):
            return str(value), None
        if isinstance(value, float):
            if not math.isfinite(value) or not value.is_integer():
                return None, "Invalid integer value"
            return str(int(value)), None
        if isinstance(value, str):
            try:
                return str(int(value.strip())), None
            except (ValueError, TypeError, OverflowError):
                return None, "Invalid integer value"
        return None, "Invalid integer value"

    if data_type == DataTypeChoices.FLOAT.value:
        if isinstance(value, bool):
            return None, "Invalid float value"
        try:
            parsed_float = float(value)
        except (ValueError, TypeError, OverflowError):
            return None, "Invalid float value"
        if not math.isfinite(parsed_float):
            return None, "Invalid float value"
        return str(parsed_float), None

    if data_type == DataTypeChoices.DATETIME.value:
        if not isinstance(value, str):
            return (
                None,
                f"Invalid datetime format. Accepted: {DateTimeFormatChoices.OPTIONS.value}",
            )
        stripped_dt = value.strip()
        for date_format in DateTimeFormatChoices.OPTIONS.value:
            try:
                dt = datetime.strptime(stripped_dt, date_format)
                return dt.strftime("%Y-%m-%d %H:%M:%S"), None
            except ValueError:
                continue
        return (
            None,
            f"Invalid datetime format. Accepted: {DateTimeFormatChoices.OPTIONS.value}",
        )

    if data_type == DataTypeChoices.ARRAY.value:
        if isinstance(value, list):
            try:
                serialized_arr = json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError, RecursionError):
                return None, "Invalid array value — not valid JSON array"
            if len(serialized_arr) > MAX_CELL_VALUE_LENGTH:
                return (
                    None,
                    f"Value exceeds maximum length of {MAX_CELL_VALUE_LENGTH} characters",
                )
            return serialized_arr, None
        if isinstance(value, str):
            try:
                strict_arr = json.loads(value)
                if isinstance(strict_arr, list):
                    # Strictly valid JSON array strings are stored verbatim;
                    # their length was already checked against MAX_CELL_VALUE_LENGTH.
                    return value, None
            except (ValueError, TypeError, json.JSONDecodeError):
                pass
        parsed, is_valid = parse_json_safely(value)
        if is_valid and isinstance(parsed, list):
            serialized_arr = json.dumps(parsed, ensure_ascii=False)
            if len(serialized_arr) > MAX_CELL_VALUE_LENGTH:
                return (
                    None,
                    f"Value exceeds maximum length of {MAX_CELL_VALUE_LENGTH} characters",
                )
            return serialized_arr, None
        return None, "Invalid array value — not valid JSON array"

    if data_type == DataTypeChoices.JSON.value:
        if isinstance(value, (dict, list)):
            try:
                serialized_json = json.dumps(value, ensure_ascii=False)
            except (TypeError, ValueError, RecursionError):
                return None, "Invalid JSON value — not valid JSON"
            if len(serialized_json) > MAX_CELL_VALUE_LENGTH:
                return (
                    None,
                    f"Value exceeds maximum length of {MAX_CELL_VALUE_LENGTH} characters",
                )
            return serialized_json, None
        if isinstance(value, str):
            try:
                strict_json = json.loads(value)
                if isinstance(strict_json, (dict, list)):
                    # Strictly valid JSON strings are stored verbatim; their
                    # length was already checked against MAX_CELL_VALUE_LENGTH.
                    return value, None
            except (ValueError, TypeError, json.JSONDecodeError):
                pass
        parsed, is_valid = parse_json_safely(value)
        if is_valid:
            serialized_json = json.dumps(parsed, ensure_ascii=False)
            if len(serialized_json) > MAX_CELL_VALUE_LENGTH:
                return (
                    None,
                    f"Value exceeds maximum length of {MAX_CELL_VALUE_LENGTH} characters",
                )
            return serialized_json, None
        return None, "Invalid JSON value — not valid JSON"

    if data_type in (
        DataTypeChoices.IMAGE.value,
        DataTypeChoices.IMAGES.value,
        DataTypeChoices.AUDIO.value,
        DataTypeChoices.DOCUMENT.value,
    ):
        return (
            None,
            f"Cannot update {data_type} cells via this tool — use the dashboard UI",
        )

    # OTHERS, PERSONA, or unknown types — store as-is
    return str(value), None


def validate_column_is_editable(column):
    """Check if a column's source type allows direct cell editing.

    Returns (is_editable: bool, error_message: str | None).
    """
    if column.source in NON_EDITABLE_SOURCE_TYPES:
        return False, (
            f"Column '{column.name}' (source: {column.source}) is not directly "
            "editable. It is managed by its source operation."
        )
    return True, None


def validate_num_rows(raw_value, max_allowed=MAX_EMPTY_ROWS_PER_REQUEST):
    """Parse and validate a num_rows value.

    Returns (num_rows: int, error_message: str | None).
    """
    try:
        num_rows = int(raw_value)
    except (ValueError, TypeError):
        return None, "Number of rows must be a valid integer"

    if num_rows <= 0:
        return None, "Number of rows must be at least 1"

    if num_rows > max_allowed:
        return None, f"Number of rows cannot exceed {max_allowed}"

    return num_rows, None


def validate_row_ids_or_select_all(row_ids, selected_all_rows):
    """Validate that either row_ids or selected_all_rows is provided.

    Returns (is_valid: bool, error_message: str | None).
    """
    if not row_ids and not selected_all_rows:
        return False, "Either row_ids or selected_all_rows must be provided"
    return True, None


def cleanup_annotation_metadata(dataset):
    """Clean up annotation label metadata after row deletion.

    Extracted from DeleteRowView for reuse in service layer.
    """
    from model_hub.models.develop_annotations import Annotations

    try:
        annotations = Annotations.objects.filter(dataset=dataset, deleted=False)
        for annot in annotations:
            for label in annot.labels.all():
                if label.type == "text":
                    existing_metadata = label.metadata or {}
                    existing_metadata[str(dataset.id)] = {}
                    label.metadata = existing_metadata
                    label.save(update_fields=["metadata"])
    except Exception as e:
        logger.warning(
            "annotation_metadata_cleanup_failed",
            dataset_id=str(dataset.id),
            error=str(e),
        )
