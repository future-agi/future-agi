"""Pure grid projections shared by live and immutable dataset tables.

Database enrichment stays in the live view. These functions only use supplied
column, row and cell attributes; snapshots supply detached value objects.
"""

import ast
import json

from model_hub.models.choices import DataTypeChoices, SourceChoices
from model_hub.serializers.contracts import DATASET_COLUMN_ROLES


def stored_column_role(source, display_config):
    """A data column's stored role, or None.

    Written by edit_dataset_behavior and add_static_column. A column that was
    never marked and one marked "none" both read as None, and so does every
    generated column.
    """
    role = display_config.get("role") if isinstance(display_config, dict) else None
    if source != SourceChoices.OTHERS.value or role not in DATASET_COLUMN_ROLES:
        return None
    return role


def format_table_column(
    column,
    existing_column_config,
    idx,
    *,
    status,
    metadata=None,
    eval_tag=None,
    avg_score=None,
    choices_map=None,
    reason_column_flag=False,
    is_numeric_eval=False,
    is_numeric_eval_percentage=False,
):
    if metadata is None:
        metadata = {"run_prompt": False, "run_prompt_id": []}
        if isinstance(column.metadata, dict):
            metadata.update(column.metadata)
    eval_tag = [] if eval_tag is None else eval_tag
    choices_map = {} if choices_map is None else choices_map
    raw_column_display_config = existing_column_config.get(str(column.id), {})
    column_display_config = (
        raw_column_display_config if isinstance(raw_column_display_config, dict) else {}
    )
    result = {
        "id": str(column.id),
        "name": column.name,
        "eval_tag": eval_tag,
        "is_frozen": column_display_config.get("is_frozen", None),
        "is_visible": column_display_config.get("is_visible", True),
        "data_type": column.data_type,
        "source_type": "text",
        "origin_type": column.source,
        "source_id": (
            column.source_id.split("-sourceid-")[1]
            if column.source_id and "-sourceid-" in column.source_id
            else column.source_id
        ),
        "average_score": avg_score,
        "order_index": idx,
        "status": status,
        "metadata": metadata,
        "choices_map": choices_map,
        "reason_column": reason_column_flag,
        "is_numeric_eval": is_numeric_eval,
        "is_numeric_eval_percentage": is_numeric_eval_percentage,
        "role": stored_column_role(column.source, column_display_config),
    }
    return result


def format_table_row(
    row,
    cells,
    *,
    annotation_status,
    search=None,
    search_results=None,
    checkpoint=lambda: None,
):
    row_data = {"row_id": str(row.id), "order": row.order}

    for cell in cells:
        checkpoint()
        response_time_ms = None
        token_count = None
        value_infos = None

        if cell.value_infos:
            try:
                metadata = {}
                value_infos = json.loads(cell.value_infos)

                if isinstance(value_infos.get("metadata", "{}"), str):
                    value_infos["metadata"] = json.loads(
                        value_infos.get("metadata", "{}")
                    )
                if isinstance(value_infos.get("metadata", {}), dict):
                    metadata = value_infos.get("metadata", {})
                    response_time_ms = metadata.get("response_time", None)
                    token_count = metadata.get("usage", {}).get("total_tokens", None)
            except (ValueError, TypeError, AttributeError):
                # Malformed value_infos JSON or metadata of an unexpected
                # shape: keep the raw value_infos and no timing/token data.
                response_time_ms = None
                token_count = None
                value_infos = cell.value_infos

        # Handle special data types that need parsing
        cell_value = cell.value
        if cell.column.data_type == DataTypeChoices.PERSONA.value:
            # Parse Python dict string format for persona data
            if isinstance(cell_value, str) and cell_value.strip().startswith("{"):
                try:
                    parsed_dict = ast.literal_eval(cell_value)
                    # Convert to proper JSON string to ensure valid JSON format
                    cell_value = json.dumps(parsed_dict)
                except (ValueError, SyntaxError):
                    # If parsing fails, keep as string
                    pass

        row_data[str(cell.column_id)] = {
            "cell_id": str(cell.id) if cell.id is not None else None,
            "cell_value": cell_value,
            "metadata": {
                "response_time_ms": response_time_ms,
                "token_count": token_count,
                "annotation": annotation_status(cell.feedback_info, cell.value),
            },
            "status": cell.status,
            "value_infos": value_infos if value_infos else cell.value_infos,
            "feedback_info": cell.feedback_info,
        }

        if search and search_results and search_results.get(str(cell.id)):
            row_data[str(cell.column_id)]["key_exists"] = search_results[
                str(cell.id)
            ].get("key_exists", False)
            row_data[str(cell.column_id)]["indices"] = search_results[str(cell.id)].get(
                "indices", None
            )

    return row_data
