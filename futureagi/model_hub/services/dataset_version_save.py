import json
import math
from copy import deepcopy
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Max
from rest_framework.exceptions import ValidationError as RequestValidationError

DEFAULT_MAX_SNAPSHOT_ROWS = 100_000
DEFAULT_MAX_SNAPSHOT_BYTES = 128 * 1024 * 1024


def _max_snapshot_rows() -> int:
    return int(
        getattr(settings, "DATASET_SNAPSHOT_MAX_ROWS", DEFAULT_MAX_SNAPSHOT_ROWS)
    )


def _max_snapshot_bytes() -> int:
    return int(
        getattr(settings, "DATASET_SNAPSHOT_MAX_BYTES", DEFAULT_MAX_SNAPSHOT_BYTES)
    )


def snapshot_size_warning(
    *, row_count: int | None = None, byte_size: int | None = None
) -> dict[str, Any]:
    max_rows = _max_snapshot_rows()
    max_bytes = _max_snapshot_bytes()
    rows_int = int(row_count) if row_count is not None else None
    bytes_int = int(byte_size) if byte_size is not None else None
    exceeds_rows = rows_int is not None and rows_int > max_rows
    exceeds_bytes = bytes_int is not None and bytes_int > max_bytes
    warning = None
    if exceeds_rows and rows_int is not None:
        warning = (
            f"Snapshots support up to {max_rows:,} rows (this dataset has "
            f"{rows_int:,} rows, which exceeds the version snapshot limit). "
            "Grid edits cannot be saved as a version snapshot above this limit."
        )
    elif exceeds_bytes:
        limit_mib = max(1, max_bytes // (1024 * 1024))
        warning = (
            f"Snapshots support up to {limit_mib} MiB of serialized row data "
            "(version snapshot size limit exceeded). "
            "Grid edits cannot be saved as a version snapshot above this limit."
        )
    return {
        "max_rows": max_rows,
        "max_bytes": max_bytes,
        "exceeds_rows": exceeds_rows,
        "exceeds_bytes": exceeds_bytes,
        "warning": warning,
    }


from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership  # noqa: E402
from model_hub.models.dataset_versions import DatasetVersion  # noqa: E402
from model_hub.models.develop_dataset import Cell, Column, Row  # noqa: E402
from model_hub.serializers.dataset_versions import dataset_version_order  # noqa: E402
from model_hub.services.bounded_dataset_read import (  # noqa: E402
    BoundedDatasetReadDeadlineExceeded,
    BoundedDatasetReadLimitExceeded,
)
from model_hub.services.dataset_cell_media import (  # noqa: E402
    discard_stored,
    is_staged_media,
    store_staged_value,
)
from model_hub.services.dataset_environments import assign_tag, is_environment  # noqa: E402
from model_hub.services.dataset_grid_rows import SYSTEM_PREFIX  # noqa: E402
from model_hub.services.dataset_read_columns import readable_columns  # noqa: E402
from model_hub.services.dataset_row_state import (  # noqa: E402
    MAX_ROW_TAGS,
    MAX_TAG_LENGTH,
    imported_context,
    user_metadata,
)
from model_hub.services.dataset_schema import user_columns  # noqa: E402
from model_hub.services.dataset_splits import touch_dataset  # noqa: E402
from model_hub.services.dataset_version_schema import (  # noqa: E402
    schema_violations,
    transform_cells,
)
from model_hub.services.dataset_version_service import (  # noqa: E402
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.services.row_activity_writes import row_activity_actor  # noqa: E402
from model_hub.utils.workspace_scope import (  # noqa: E402
    request_workspace,
    scoped_dataset_queryset,
)
from tfc.utils import ssrf_guard as _ssrf_guard  # noqa: E402


def https_refusal_message(exc: BaseException) -> str | None:
    fn = getattr(_ssrf_guard, "https_refusal_message", None)
    return fn(exc) if callable(fn) else None


FORMAT = "dataset-rows-v1"


class SaveError(Exception):
    def __init__(self, message, status=400):
        self.message, self.status = message, status


def require(condition, message):
    if not condition:
        raise SaveError(message)


def source_version(dataset, reference):
    versions = DatasetVersion.all_objects.filter(dataset=dataset).annotate(
        **dataset_version_order()
    )
    if type(reference) in (str, int) and str(reference).isdigit():
        number = int(reference)
        require(0 < number <= 2147483647, "Invalid version number.")
        version = versions.order_by("created_at", "id")[number - 1 : number].first()
    else:
        try:
            version = versions.filter(id=UUID(str(reference))).first()
        except (ValueError, TypeError, AttributeError):
            version = None
    if version is None or version.deleted:
        raise SaveError("Version not found", 404)
    return version


def saved_rows(version):
    require(
        version.metadata.get("snapshot_format") == FORMAT,
        "This version has no restorable row snapshot.",
    )
    max_rows = _max_snapshot_rows()
    rows = {}
    for item in version.items.filter(deleted=False).iterator(chunk_size=2000):
        data = item.metadata
        require(
            isinstance(item.input, dict)
            and isinstance(data, dict)
            and isinstance(item.input.get("values"), dict)
            and isinstance(data.get("row_id"), str)
            and type(data.get("order")) is int
            and isinstance(data.get("metadata"), dict)
            and "values" not in data,
            "Invalid row snapshot.",
        )
        require(data["row_id"] not in rows, "Duplicate snapshot row.")
        string_ids(data.get("split_ids"))
        rows[data["row_id"]] = {
            "values": deepcopy(item.input["values"]),
            **deepcopy(data),
        }
    require(len(rows) <= max_rows, f"Snapshots support at most {max_rows:,} rows.")
    return rows


def live_rows(dataset, columns):
    max_rows = _max_snapshot_rows()
    rows = list(
        Row.objects.select_for_update()
        .filter(dataset=dataset)
        .order_by("order", "id")[: max_rows + 1]
    )
    require(len(rows) <= max_rows, f"Snapshots support at most {max_rows:,} rows.")
    result: dict[str, dict[str, Any]] = {
        str(row.id): {
            "values": {},
            "row_id": str(row.id),
            "order": row.order,
            "metadata": row.metadata or {},
            "split_ids": [],
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }
        for row in rows
    }
    size = len(json.dumps(result, ensure_ascii=False).encode("utf-8"))
    max_bytes = _max_snapshot_bytes()
    require(
        size <= max_bytes, f"Row snapshot exceeds {max_bytes // (1024 * 1024)} MiB."
    )
    for cell in (
        Cell.objects.select_for_update()
        .filter(
            row__dataset=dataset,
            row__deleted=False,
            column_id__in=columns,
        )
        .iterator(chunk_size=2000)
    ):
        row_key = str(cell.row_id)
        if row_key not in result:
            continue
        size += len(json.dumps(cell.value, ensure_ascii=False).encode("utf-8")) + 40
        require(
            size <= max_bytes, f"Row snapshot exceeds {max_bytes // (1024 * 1024)} MiB."
        )
        result[row_key]["values"][str(cell.column_id)] = cell.value
    for row_id, split_id in (
        DatasetSplitMembership.objects.filter(
            split__dataset=dataset,
        )
        .order_by("split_id")
        .values_list("row_id", "split_id")
    ):
        row_key = str(row_id)
        if row_key in result:
            result[row_key]["split_ids"].append(str(split_id))
    return result


def row_content(rows):
    fields = ("values", "order", "metadata", "split_ids")
    return {key: {field: row[field] for field in fields} for key, row in rows.items()}


def string_ids(value):
    require(
        isinstance(value, list)
        and len(value) <= 10000
        and all(isinstance(item, str) for item in value),
        "Expected a bounded list of identifiers.",
    )
    return list(dict.fromkeys(value))


def cell_text(value):
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def reconcile_snapshot(dataset, version, columns, pending_columns, splits):
    past = saved_rows(version)
    definitions = version.metadata.get("columns", [])
    definitions_splits = version.metadata.get("splits", [])
    require(
        isinstance(definitions, list) and isinstance(definitions_splits, list),
        "Invalid snapshot definitions.",
    )
    for definition in definitions:
        require(
            isinstance(definition, dict)
            and definition.get("source") == "OTHERS"
            and all(
                isinstance(definition.get(k), str) for k in ("id", "name", "data_type")
            ),
            "Unsupported historical column definition.",
        )
        key = definition.get("id")
        try:
            original = Column.all_objects.filter(pk=UUID(str(key))).first()
        except ValueError:
            raise SaveError("Invalid snapshot column.") from None
        require(
            original is None or original.dataset_id == dataset.id,
            "Invalid snapshot column scope.",
        )
        require(
            original is None
            or (
                original.data_type == definition.get("data_type")
                and original.source == definition.get("source")
            ),
            "Restore cannot change a column's data type or source.",
        )
        if key not in columns:
            require(
                not any(c.name == definition["name"] for c in columns.values()),
                "A different column now uses the historical column name.",
            )
            columns[key] = Column(
                id=key,
                dataset=dataset,
                **{k: definition[k] for k in ("name", "data_type", "source")},
                metadata=definition.get("metadata", {}),
            )
            pending_columns.add(key)
    for definition in definitions_splits:
        require(
            isinstance(definition, dict)
            and all(
                isinstance(definition.get(k), str) for k in ("id", "name", "color")
            ),
            "Invalid snapshot split.",
        )
        try:
            original_split = DatasetSplit.objects.filter(
                pk=UUID(str(definition.get("id"))),
            ).first()
        except ValueError:
            raise SaveError("Invalid snapshot split.") from None
        require(
            original_split is None or original_split.dataset_id == dataset.id,
            "Invalid snapshot split scope.",
        )
        if original_split is None:
            key = definition["id"]
            require(
                not any(
                    s.name == definition["name"] and str(s.id) != key
                    for s in splits.values()
                ),
                "A different split now uses the historical split name.",
            )
            splits.setdefault(
                key,
                DatasetSplit(
                    dataset=dataset,
                    **{k: definition[k] for k in ("id", "name", "color")},
                ),
            )
    return past


def validate_selection_filters(filters, columns=None):
    """Reject predicates the best-effort table reader could skip or partly apply."""
    message = "Invalid selection filters."
    require(isinstance(filters, list) and len(filters) <= 100, message)
    comparisons = (
        "equals",
        "not_equals",
        "greater_than",
        "less_than",
        "greater_than_or_equal",
        "less_than_or_equal",
        "between",
        "not_between",
    )
    text_types = ("text", "array", "categorical", "thumbs", "annotator")
    for item in filters:
        require(
            isinstance(item, dict)
            and isinstance(item.get("column_id"), str)
            and item["column_id"]
            and "::" not in item["column_id"]
            and (columns is None or item["column_id"] in columns)
            and isinstance(item.get("filter_config"), dict),
            message,
        )
        config = item["filter_config"]
        kind, op = config.get("filter_type"), config.get("filter_op")
        value = config.get("filter_value")
        require(isinstance(op, str), message)
        null_op = op in ("is_null", "is_not_null")
        require(
            kind in text_types + ("number", "boolean", "datetime")
            or (kind in (None, "") and null_op),
            message,
        )
        if null_op:
            continue
        require("filter_value" in config, message)
        if kind == "boolean":
            require(
                op in ("equals", "not_equals")
                and type(value) in (bool, str)
                and str(value).lower() in ("true", "false"),
                message,
            )
        elif kind in ("number", "datetime"):
            require(op in comparisons, message)
            is_range = op in ("between", "not_between")
            require(
                not is_range or (isinstance(value, list) and len(value) == 2), message
            )
            operands = value if is_range else [value]
            parsed: list[Any] = []
            for operand in operands:
                try:
                    if kind == "number":
                        require(type(operand) in (str, int, float), message)
                        # float() also reads "1_000" and non-ASCII digits. The reader
                        # of a path does not: not_equals would keep every number.
                        digits = str(operand)
                        require(digits.isascii() and "_" not in digits, message)
                        number = float(operand)
                        require(math.isfinite(number), message)
                        parsed.append(number)
                    else:
                        require(isinstance(operand, str), message)
                        parsed.append(datetime.strptime(operand, "%Y-%m-%d %H:%M:%S"))
                except (ValueError, TypeError, OverflowError):
                    raise SaveError(message) from None
            require(not is_range or parsed[0] <= parsed[1], message)
        else:
            require(
                op
                in (
                    "equals",
                    "not_equals",
                    "contains",
                    "not_contains",
                    "starts_with",
                    "ends_with",
                    "in",
                    "not_in",
                ),
                message,
            )
            require(op not in ("in", "not_in") or isinstance(value, list), message)
            operands = value if isinstance(value, list) else [value]
            require(
                operands
                and all(
                    type(term) in (str, int, float, bool)
                    and (type(term) is not float or math.isfinite(term))
                    for term in operands
                ),
                message,
            )


def selection_ids(dataset, selection):
    from model_hub.views.develop_dataset import GetDatasetTableView

    require(
        isinstance(selection, dict)
        and not set(selection)
        - {
            "filters",
            "exclude_row_ids",
            "search",
            "mode",
            "selected_all_rows",
        },
        "Invalid row selection.",
    )
    require(selection.get("selected_all_rows", True) is True, "Invalid row selection.")
    require(isinstance(selection.get("search", {}), dict), "Invalid row selection.")
    filters = selection.get("filters", [])
    require(
        isinstance(filters, list) and all(isinstance(item, dict) for item in filters),
        "Invalid selection filters.",
    )
    # Filters read stored live results, not the writable snapshot's OTHERS subset.
    columns = {str(c.id): c for c in readable_columns(dataset)}
    # System filters are validated where they are applied. A path inside a column
    # is checked there too, but its operator and value are taken as given: this
    # contract has no filter shape, so check them here as for a whole column.
    keys = [str(item.get("column_id") or "") for item in filters]
    validate_selection_filters(
        [
            {**item, "column_id": key.split("::", 1)[0]}
            for key, item in zip(keys, filters, strict=True)
            if not key.startswith(SYSTEM_PREFIX)
        ],
        columns=columns,
    )
    excluded = string_ids(selection.get("exclude_row_ids", []))
    errors: list[Any] = []
    view = GetDatasetTableView()
    cells = Cell.objects.filter(
        dataset=dataset,
        row__dataset=dataset,
        column__dataset=dataset,
        column_id__in=columns,
        row__deleted=False,
        deleted=False,
    )
    try:
        selected, _ = view._matching_rows(
            dataset,
            cells,
            Row.objects.filter(dataset=dataset),
            filters,
            selection.get("search"),
            errors,
            columns,
            strict=True,
        )
    except (
        BoundedDatasetReadDeadlineExceeded,
        BoundedDatasetReadLimitExceeded,
    ) as error:
        raise SaveError(
            "These filters read too much of this dataset. Nothing was saved. Add a "
            "filter that keeps fewer rows, or try again."
        ) from error
    except (
        ValueError,
        TypeError,
        OverflowError,
        ValidationError,
        RequestValidationError,
        AttributeError,
    ):
        raise SaveError("Invalid selection filters.") from None
    require(not errors, "Invalid selection filters.")
    return [
        str(key)
        for key in selected.values_list("id", flat=True)
        if str(key) not in excluded
    ]


def store_staged_media(dataset, rows, before, columns, uploaded=None):
    """Upload edited document/image/audio cells that are still ``data:`` values.

    Runs before any database write, so a refused file fails the whole save.
    Rewrites the values in place and returns the ``value_infos`` per row and
    column, the same ones a classic cell edit stores.

    Every object this write creates is appended to ``uploaded`` as
    ``(bucket, key)`` (never a URL that was already stored), so the caller can discard the
    objects if the save does not commit. Without a caller list, a failure here
    discards what this call stored.
    """
    own = uploaded is None
    uploaded = [] if own else uploaded
    try:
        return _store_staged_media(dataset, rows, before, columns, uploaded)
    except BaseException:
        if own:
            discard_stored(uploaded)
        raise


def _store_staged_media(dataset, rows, before, columns, uploaded):
    infos: dict[str, dict[str, Any]] = {}
    for row_id, state in rows.items():
        old = before.get(row_id, {}).get("values", {})
        for key, value in state["values"].items():
            column = columns[key]
            if value == old.get(key) or not is_staged_media(column.data_type, value):
                continue
            try:
                stored, cell_infos = store_staged_value(
                    column, value, dataset.id, uploaded=uploaded
                )
            except Exception as exc:
                raise SaveError(
                    https_refusal_message(exc) or str(exc) or "Invalid media value"
                ) from exc
            state["values"][key] = stored
            infos.setdefault(row_id, {})[key] = json.dumps(cell_infos)
    return infos


def save_version(request, dataset_id, data):
    """Save a version; media uploaded for it is removed if it does not commit."""
    uploaded: list[Any] = []
    try:
        return _save_version(request, dataset_id, data, uploaded)
    except BaseException:
        discard_stored(uploaded)
        raise


@transaction.atomic
def _save_version(request, dataset_id, data, uploaded):
    dataset = (
        scoped_dataset_queryset(request)
        .select_for_update(of=("self",))
        .filter(id=dataset_id)
        .first()
    )
    if dataset is None:
        raise SaveError("Dataset not found", 404)
    workspace = dataset.workspace or request_workspace(request)
    if not request.user.can_access_organization(dataset.organization) or (
        workspace is None or not request.user.can_write_to_workspace(workspace)
    ):
        raise SaveError("Workspace write access required.", 403)
    latest = (
        DatasetVersion.objects.filter(dataset=dataset)
        .order_by("-created_at", "-id")
        .first()
    )
    if data["base_version_id"] != (latest.id if latest else None):
        raise SaveError("dataset_version_conflict", 409)
    columns = {
        str(column.id): column
        for column in user_columns(dataset)
        if column.source == "OTHERS"
    }
    before = live_rows(dataset, columns)
    pending_columns: set[str] = set()
    splits = {str(s.id): s for s in DatasetSplit.objects.filter(dataset=dataset)}
    existing_splits = set(splits)
    rows = deepcopy(before)
    row_id_map: dict[str, str] = {}
    touched: dict[str, Any] = {}
    selected_restores = {}
    high = Row.all_objects.filter(dataset=dataset).aggregate(top=Max("order"))["top"]
    high = -1 if high is None else high
    environment = deepcopy((dataset.dataset_config or {}).get("environment", {}))
    previous_environment = deepcopy(environment)
    restored = (
        source_version(dataset, data["restore_from"])
        if "restore_from" in data
        else None
    )
    if restored:
        rows = reconcile_snapshot(dataset, restored, columns, pending_columns, splits)
        environment = deepcopy(restored.metadata.get("environment", {}))
        historical_columns = {c["id"] for c in restored.metadata.get("columns", [])}
        for key, state in rows.items():
            later_values = {
                col: value
                for col, value in before.get(key, {}).get("values", {}).items()
                if col not in historical_columns
            }
            state["values"] = {**later_values, **state["values"]}
        if (
            row_content(rows) == row_content(before)
            and environment == previous_environment
        ):
            raise SaveError(
                f"v{restored.number} already matches the latest version. "
                "Nothing to restore."
            )
        restored_rows = {}
        for key, state in rows.items():
            if key not in before:
                high += 1
                key, state["order"] = str(uuid4()), high
            restored_rows[key] = state
        rows = restored_rows
    for op in data.get("operations", []):
        kind = op.get("op")
        require(isinstance(kind, str), "Operation must have a string op.")
        allowed = {
            "add_row": {
                "temp_id",
                "cells",
                "cells_by_column_id",
                "metadata",
                "split_ids",
                "split_names",
                "source",
                "kind",
                "status",
                "status_reason",
                "expected_source",
                "production",
                "content",
            },
            "update_cell": {"row_id", "column_id", "value", "source"},
            "delete_rows": {"row_ids", "selection"},
            "set_splits": {"row_ids", "add", "remove"},
            "set_tags": {"row_ids", "add", "remove"},
            "set_status": {"row_ids", "status", "reason"},
            "set_environment": {
                "image",
                "resources",
                "env_vars",
                "setup_commands",
                "timeout_seconds",
                "network",
                "description",
                "mcp",
                "reset_command",
                "suite_checks",
            },
            "set_row_metadata": {"row_id", "metadata"},
            "restore_rows": {"row_ids", "from_version"},
        }
        require(
            kind in allowed
            and not set(op)
            - allowed[kind]
            - {
                "op",
                "description_hint",
            },
            "Unknown operation or unsupported operation fields.",
        )
        if "description_hint" in op:
            require(
                isinstance(op["description_hint"], str),
                "description_hint must be text.",
            )
            # A UI note suggestion, not row provenance or environment config.
            op = {key: value for key, value in op.items() if key != "description_hint"}
        if kind == "add_row":
            values = deepcopy(op.get("cells_by_column_id", {}))
            cells = op.get("cells", {})
            require(
                isinstance(values, dict) and isinstance(cells, dict),
                "Cells must be an object.",
            )
            by_name = {c.name: key for key, c in columns.items()}
            require(len(by_name) == len(columns), "Column names must be unique.")
            for key, value in cells.items():
                values.setdefault(by_name.get(key, key), value)
            require(not set(values) - columns.keys(), "Unknown dataset column.")
            transform_cells(
                values,
                columns,
                (dataset.dataset_config or {}).get(
                    "schema",
                    {},
                )
                or {},
            )
            row_id = str(uuid4())
            temp = op.get("temp_id")
            require(
                temp is None
                or (isinstance(temp, str) and temp and temp not in row_id_map),
                "Invalid or duplicate temp_id.",
            )
            if temp:
                row_id_map[temp] = row_id
            metadata = op.get("metadata", {})
            require(isinstance(metadata, dict), "Metadata must be an object.")
            require(
                "status" not in op
                or op["status"]
                in {
                    "draft",
                    "needs_review",
                    "approved",
                    "archived",
                },
                "Invalid row status.",
            )
            metadata = {
                "metadata": deepcopy(metadata),
                **imported_context(op, strict=True),
            }
            for key in ("source", "status", "status_reason"):
                if key in op:
                    metadata[key] = deepcopy(op[key])
            if isinstance(metadata.get("source"), dict):
                metadata["source"]["by"] = {
                    "id": str(request.user.id),
                    "name": request.user.name or "Member",
                }
            split_ids = string_ids(op.get("split_ids", []))
            for name in string_ids(op.get("split_names", [])):
                require(0 < len(name.strip()) <= 30, "Invalid split name.")
                split = next(
                    (s for s in splits.values() if s.name == name.strip()), None
                )
                if split is None:
                    split = DatasetSplit(dataset=dataset, name=name.strip())
                    splits[str(split.id)] = split
                split_ids.append(str(split.id))
            high += 1
            rows[row_id] = {
                "values": values,
                "metadata": metadata,
                "order": high,
                "split_ids": sorted(set(split_ids)),
            }
            touched[row_id] = None
        elif kind == "restore_rows":
            require(
                op.get("from_version") not in (None, ""),
                "Name the version to restore from.",
            )
            source = source_version(dataset, op["from_version"])
            past = reconcile_snapshot(
                dataset,
                source,
                columns,
                pending_columns,
                splits,
            )
            ids = string_ids(op.get("row_ids", []))
            require(ids, "Select rows to restore.")
            for row_id in ids:
                try:
                    original = Row.all_objects.get(dataset=dataset, id=UUID(row_id))
                except (Row.DoesNotExist, ValueError):
                    raise SaveError("Row not found", 404) from None
                require(
                    row_id not in rows and original.deleted,
                    f"Row {original.order + 1} is already in the latest version.",
                )
                require(
                    row_id in past,
                    f"Row {original.order + 1} was not in v{source.number}.",
                )
                require(
                    not any(r["order"] == past[row_id]["order"] for r in rows.values()),
                    "The original row number is already in use.",
                )
                rows[row_id] = past[row_id]
                selected_restores[row_id] = source.number
                touched[row_id] = None
        elif kind == "set_environment":
            require(
                isinstance(op.get("image", environment.get("image")), str),
                "Environment image must be text.",
            )
            environment.update({k: v for k, v in op.items() if k != "op"})
        else:
            if kind == "delete_rows" and "selection" in op:
                require("row_ids" not in op, "Choose row_ids or selection.")
                op = {**op, "row_ids": selection_ids(dataset, op["selection"])}
            ids = string_ids(
                [op.get("row_id")]
                if kind in {"update_cell", "set_row_metadata"}
                else op.get("row_ids")
            )
            for raw_id in ids:
                row_id = row_id_map.get(raw_id, raw_id)
                require(row_id in rows, "Unknown or inaccessible dataset row.")
                row = rows[row_id]
                if kind == "delete_rows":
                    del rows[row_id]
                elif kind == "update_cell":
                    require(
                        isinstance(op.get("column_id"), str)
                        and op["column_id"] in columns
                        and "value" in op,
                        "Unknown column or missing value.",
                    )
                    row["values"][op["column_id"]] = op["value"]
                    if row_id not in touched:
                        touched[row_id] = set()
                    if touched[row_id] is not None:
                        touched[row_id].add(op["column_id"])
                    if "source" in op:
                        require(isinstance(op["source"], dict), "Invalid cell source.")
                        row["metadata"].setdefault("cell_sources", {})[
                            op["column_id"]
                        ] = {
                            **op["source"],
                            "by": {
                                "id": str(request.user.id),
                                "name": request.user.name,
                            },
                        }
                elif kind == "set_row_metadata":
                    require(
                        isinstance(op.get("metadata"), dict),
                        "Metadata must be an object.",
                    )
                    row["metadata"]["metadata"] = {
                        **user_metadata(row["metadata"]),
                        **deepcopy(op["metadata"]),
                    }
                elif kind == "set_status":
                    require(
                        op.get("status")
                        in {
                            "draft",
                            "needs_review",
                            "approved",
                            "archived",
                        },
                        "Invalid row status.",
                    )
                    reason = op.get("reason") or ""
                    require(isinstance(reason, str), "Status reason must be text.")
                    require(
                        op["status"] != "archived" or reason.strip(),
                        "Add a reason to archive rows.",
                    )
                    row["metadata"].update(
                        status=op["status"], status_reason=reason.strip() or None
                    )
                else:
                    add, remove = (
                        string_ids(op.get(key, [])) for key in ("add", "remove")
                    )
                    if kind == "set_tags":
                        metadata = user_metadata(row["metadata"])
                        tags = string_ids(metadata.get("tags", []))
                        added = [t.strip() for t in add if t.strip()]
                        require(
                            all(len(t) <= MAX_TAG_LENGTH for t in added),
                            f"Tag names must be at most {MAX_TAG_LENGTH} characters.",
                        )
                        metadata["tags"] = list(
                            dict.fromkeys([t for t in tags if t not in remove] + added)
                        )
                        require(
                            len(metadata["tags"]) <= MAX_ROW_TAGS,
                            f"Each row may have at most {MAX_ROW_TAGS} tags.",
                        )
                        row["metadata"]["metadata"] = metadata
                    else:
                        require(
                            not set(add + remove) - splits.keys(),
                            "Unknown or inaccessible dataset split.",
                        )
                        row["split_ids"] = sorted(
                            (set(row["split_ids"]) - set(remove)) | set(add)
                        )
    require(
        row_content(rows) != row_content(before) or environment != previous_environment,
        "There are no changes to save.",
    )
    max_rows = _max_snapshot_rows()
    require(len(rows) <= max_rows, f"Snapshots support at most {max_rows:,} rows.")
    for row in rows.values():
        require(
            not set(row["values"]) - columns.keys(),
            "Unknown or inaccessible dataset column.",
        )
        require(len(row["split_ids"]) <= 100, "Expected at most 100 split identifiers.")
        require(
            not set(row["split_ids"]) - splits.keys(),
            "Unknown or inaccessible dataset split.",
        )
    violations = schema_violations(dataset, rows, columns, touched, row_id_map)
    if violations:
        count = len(violations)
        noun = "change doesn't" if count == 1 else "changes don't"
        raise SaveError(
            {
                "code": "schema_violation",
                "violations": violations,
                "message": f"{count} {noun} match the schema",
            },
            422,
        )
    for row in rows.values():
        row["values"] = {key: cell_text(value) for key, value in row["values"].items()}
    media_infos = store_staged_media(dataset, rows, before, columns, uploaded)
    if data.get("tag") and is_environment(dataset, data["tag"]):
        require(
            data.get("description", "").strip(), "Add a note to move an environment"
        )
    # A restored tombstone consumes live capacity just like a newly allocated row.
    # Check the final total, even when deletions offset additions. Stale, invalid,
    # no-op and edit-only requests never reach this optional transactional hook.
    if rows.keys() - before.keys():
        from model_hub.views import develop_dataset as row_views

        guard = row_views.log_and_deduct_cost_for_resource_request
        if guard is not None:
            entry = guard(
                organization=dataset.organization,
                api_call_type=row_views.APICallTypeChoices.ROW_ADD.value,
                config={"total_rows": len(rows)},
                workspace=workspace,
            )
            if (
                entry is None
                or entry.status == row_views.APICallStatusChoices.RESOURCE_LIMIT.value
            ):
                raise SaveError(row_views.ROW_LIMIT_REACHED_MESSAGE, 429)
            entry.status = row_views.APICallStatusChoices.SUCCESS.value
            entry.save()
    # No definition, row, environment or snapshot write precedes admission.
    for key in pending_columns:
        column = columns[key]
        columns[key], _ = Column.all_objects.update_or_create(
            id=key,
            dataset=dataset,
            defaults={
                "name": column.name,
                "data_type": column.data_type,
                "source": column.source,
                "metadata": column.metadata,
                "deleted": False,
                "deleted_at": None,
            },
        )
    DatasetSplit.objects.bulk_create(
        [split for key, split in splits.items() if key not in existing_splits]
    )
    dataset.dataset_config = {
        **(dataset.dataset_config or {}),
        "environment": environment,
    }
    dataset.save(update_fields=["dataset_config"])
    with row_activity_actor(request.user):
        for row_id in before.keys() - rows.keys():
            Row.objects.get(dataset=dataset, id=row_id).delete()
        for row_id, state in rows.items():
            if state == before.get(row_id):
                continue
            row, _ = Row.all_objects.update_or_create(
                dataset=dataset,
                id=row_id,
                defaults={
                    "order": state["order"],
                    "metadata": state["metadata"],
                    "deleted": False,
                    "deleted_at": None,
                },
            )
            Cell.objects.filter(row=row, column_id__in=columns).exclude(
                column_id__in=state["values"],
            ).update(deleted=True)
            for key, value in state["values"].items():
                cells = Cell.objects.filter(row=row, column_id=key)
                extra = (
                    {"value_infos": media_infos[row_id][key]}
                    if key in media_infos.get(row_id, {})
                    else {}
                )
                if not cells.update(value=value, **extra):
                    Cell.objects.bulk_create(
                        [
                            Cell(
                                dataset=dataset,
                                row=row,
                                column_id=key,
                                value=value,
                                **extra,
                            )
                        ]
                    )
            DatasetSplitMembership.objects.filter(row=row).delete()
            DatasetSplitMembership.objects.bulk_create(
                [
                    DatasetSplitMembership(row=row, split_id=key)
                    for key in state["split_ids"]
                ]
            )
    snapshots = live_rows(dataset, columns)
    selected_restores = {
        key: number
        for key, number in selected_restores.items()
        if key in snapshots and key not in before
    }
    for key, number in selected_restores.items():
        snapshots[key]["restored_from"] = number
    sources = set(selected_restores.values())
    summary = (
        {
            "restored": len(selected_restores),
            "restored_from": sources.pop() if len(sources) == 1 else None,
        }
        if selected_restores
        else {}
    )
    items = [
        DatasetVersionItemInput(
            input={"values": state.pop("values")},
            metadata=state,
            legacy_row_id=UUID(row_id),
        )
        for row_id, state in snapshots.items()
    ]
    order = {key: index for index, key in enumerate(dataset.column_order or [])}
    version = create_dataset_version(
        dataset=dataset,
        items=items,
        created_by=request.user,
        parent_version=latest,
        description=data.get("description", ""),
        metadata={
            "environment": environment,
            "snapshot_format": FORMAT,
            **({"row_change_summary": summary} if summary else {}),
            "columns": [
                {
                    "id": str(c.id),
                    "name": c.name,
                    "data_type": c.data_type,
                    "source": c.source,
                    "metadata": c.metadata or {},
                }
                for c in sorted(
                    columns.values(),
                    key=lambda c: (
                        order.get(str(c.id), len(order)),
                        c.created_at,
                        c.id,
                    ),
                )
            ],
            "splits": [
                {"id": str(s.id), "name": s.name, "color": s.color}
                for s in DatasetSplit.objects.filter(dataset=dataset)
            ],
        },
    )
    if data.get("tag"):
        assign_tag(
            dataset, version, data["tag"], data.get("description", ""), request.user
        )
    touch_dataset(dataset)
    version.item_count = len(items)  # type: ignore[attr-defined]
    return version, {key: value for key, value in row_id_map.items() if value in rows}
