"""Dataset-backed source support for Eval Tasks (E729-5, zero migrations).

Stores dataset source configuration and an idempotent per-row progress ledger
inside ``EvalTask.filters`` so existing task tables need no schema changes.
"""

from __future__ import annotations

import copy
import json
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

SOURCE_TYPE_TRACE = "trace"
SOURCE_TYPE_DATASET = "dataset"
VALID_SOURCE_TYPES = frozenset({SOURCE_TYPE_TRACE, SOURCE_TYPE_DATASET})

DATASET_PROGRESS_KEY = "dataset_progress"
DATASET_FILTER_KEYS = frozenset(
    {
        "source_type",
        "dataset_id",
        "dataset_name",
        "dataset_version_id",
        "row_ids",
        "column_mapping",
        DATASET_PROGRESS_KEY,
    }
)

_MAX_ERROR_CHARS = 300


class DatasetSourceError(ValueError):
    """Raised when a dataset-sourced eval task configuration is invalid."""


class DatasetAccessDeniedError(DatasetSourceError):
    """Raised when the requested dataset is outside the caller's tenant scope."""


@dataclass(frozen=True)
class DatasetSourceConfig:
    dataset_id: str
    source_type: str = SOURCE_TYPE_DATASET
    dataset_name: str | None = None
    dataset_version_id: str | None = None
    row_ids: list[str] | None = None
    column_mapping: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "source_type": self.source_type,
            "dataset_id": self.dataset_id,
        }
        if self.dataset_name:
            payload["dataset_name"] = self.dataset_name
        if self.dataset_version_id:
            payload["dataset_version_id"] = self.dataset_version_id
        if self.row_ids is not None:
            payload["row_ids"] = list(self.row_ids)
        if self.column_mapping:
            payload["column_mapping"] = dict(self.column_mapping)
        return payload


def _parse_uuid_str(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise DatasetSourceError(f"{field_name} must be a non-empty UUID string.")
    try:
        return str(uuid.UUID(value.strip()))
    except (ValueError, AttributeError, TypeError) as exc:
        raise DatasetSourceError(f"{field_name} must be a valid UUID.") from exc


def validate_dataset_source_config(raw: Mapping[str, Any]) -> DatasetSourceConfig:
    """Validate and normalize dataset source fields for an EvalTask."""
    if not isinstance(raw, Mapping):
        raise DatasetSourceError("Dataset source configuration must be an object.")

    source_type = raw.get("source_type", SOURCE_TYPE_DATASET)
    if source_type != SOURCE_TYPE_DATASET:
        raise DatasetSourceError(
            f"Unsupported source_type '{source_type}'. Expected '{SOURCE_TYPE_DATASET}'."
        )

    dataset_id = _parse_uuid_str(raw.get("dataset_id"), field_name="dataset_id")

    dataset_name_raw = raw.get("dataset_name")
    dataset_name: str | None = None
    if dataset_name_raw is not None:
        if not isinstance(dataset_name_raw, str):
            raise DatasetSourceError("dataset_name must be a string.")
        stripped_name = dataset_name_raw.strip()
        if stripped_name:
            dataset_name = stripped_name[:255]

    version_raw = raw.get("dataset_version_id")
    dataset_version_id: str | None = None
    if version_raw not in (None, ""):
        dataset_version_id = _parse_uuid_str(
            version_raw, field_name="dataset_version_id"
        )

    row_ids_raw = raw.get("row_ids")
    row_ids: list[str] | None = None
    if row_ids_raw is not None:
        if not isinstance(row_ids_raw, list):
            raise DatasetSourceError("row_ids must be a list of non-empty row IDs.")
        seen: set[str] = set()
        normalized_rows: list[str] = []
        for item in row_ids_raw:
            if not isinstance(item, str) or not item.strip():
                raise DatasetSourceError(
                    "row_ids must contain only non-empty string identifiers."
                )
            key = item.strip()
            if key not in seen:
                seen.add(key)
                normalized_rows.append(key)
        row_ids = normalized_rows

    mapping_raw = raw.get("column_mapping")
    column_mapping: dict[str, str] = {}
    if mapping_raw is not None:
        if not isinstance(mapping_raw, Mapping):
            raise DatasetSourceError(
                "column_mapping must be an object mapping input variables to column names."
            )
        for var_name, col_name in mapping_raw.items():
            if not isinstance(var_name, str) or not var_name.strip():
                raise DatasetSourceError(
                    "column_mapping keys must be non-empty strings."
                )
            if not isinstance(col_name, str) or not col_name.strip():
                raise DatasetSourceError(
                    "column_mapping values must be non-empty dataset column names."
                )
            column_mapping[var_name.strip()] = col_name.strip()

    return DatasetSourceConfig(
        source_type=SOURCE_TYPE_DATASET,
        dataset_id=dataset_id,
        dataset_name=dataset_name,
        dataset_version_id=dataset_version_id,
        row_ids=row_ids,
        column_mapping=column_mapping,
    )


def _filters_of(filters_or_task: Any) -> dict[str, Any]:
    if isinstance(filters_or_task, Mapping):
        return dict(filters_or_task)
    raw = getattr(filters_or_task, "filters", None)
    return dict(raw) if isinstance(raw, Mapping) else {}


def is_dataset_sourced_task(filters_or_task: Any) -> bool:
    """Return True when the task or filter dict declares a dataset source."""
    filters = _filters_of(filters_or_task)
    return filters.get("source_type") == SOURCE_TYPE_DATASET and bool(
        filters.get("dataset_id")
    )


def is_dataset_task(task: Any) -> bool:
    """Return True for a task dataset scoring may run (``ensure_dataset_task``).

    A continuous Observe task that still carries dataset keys from an old
    attach is not one: it runs on traces and is edited as a trace task.
    """
    from tracer.models.eval_task import RunType

    return (
        is_dataset_sourced_task(task)
        and getattr(task, "run_type", None) != RunType.CONTINUOUS
    )


def without_dataset_source(filters: Mapping[str, Any] | None) -> dict[str, Any]:
    """Return the trace filter keys of ``filters``, as the edit form sends them."""
    return {
        key: value
        for key, value in dict(filters or {}).items()
        if key not in DATASET_FILTER_KEYS
    }


def keep_dataset_source(
    stored_filters: Mapping[str, Any] | None,
    new_filters: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """Return ``new_filters`` carrying the stored task's dataset source.

    An edit cannot send the dataset keys: the request filter schema rejects
    them. Replacing a dataset task's filters therefore keeps its dataset,
    version, selected rows, column mapping and progress ledger as stored.
    """
    merged = without_dataset_source(new_filters)
    for key, value in dict(stored_filters or {}).items():
        if key in DATASET_FILTER_KEYS:
            merged[key] = copy.deepcopy(value)
    return merged


def clear_dataset_progress(task: Any) -> None:
    """Forget which rows a dataset task has scored, for a Delete & rerun."""
    filters = _filters_of(task)
    if DATASET_PROGRESS_KEY not in filters:
        return
    filters.pop(DATASET_PROGRESS_KEY)
    task.filters = filters
    task.save(update_fields=["filters"])


def extract_dataset_source(filters_or_task: Any) -> DatasetSourceConfig | None:
    """Extract and validate a task's DatasetSourceConfig, or None for trace tasks."""
    filters = _filters_of(filters_or_task)
    if filters.get("source_type") != SOURCE_TYPE_DATASET:
        return None
    return validate_dataset_source_config(filters)


def attach_dataset_source_to_filters(
    base_filters: Mapping[str, Any] | None,
    config: DatasetSourceConfig,
) -> dict[str, Any]:
    """Return a new filters dict carrying the normalized dataset source config."""
    merged = copy.deepcopy(dict(base_filters or {}))
    for key in (
        "dataset_name",
        "dataset_version_id",
        "row_ids",
        "column_mapping",
    ):
        merged.pop(key, None)
    merged.update(config.to_dict())
    return merged


def _same_id(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return False
    return str(left) == str(right)


def resolve_tenant_scoped_dataset(
    dataset_id: str,
    *,
    organization_id: Any,
    workspace_id: Any = None,
    workspace_is_default: bool = False,
    dataset_lookup: Callable[[str], Any] | None = None,
) -> Any:
    """Load a dataset strictly inside the caller's organization & workspace.

    Raises ``DatasetAccessDeniedError`` if the dataset does not exist, is
    soft-deleted, or belongs to a different organization or workspace.
    """
    normalized_id = _parse_uuid_str(dataset_id, field_name="dataset_id")
    if organization_id is None:
        raise DatasetAccessDeniedError("Caller organization is required.")

    if dataset_lookup is not None:
        dataset = dataset_lookup(normalized_id)
        if dataset is None or getattr(dataset, "deleted", False):
            raise DatasetAccessDeniedError(
                "Dataset not found in caller organization or workspace."
            )
        ds_org_id = getattr(dataset, "organization_id", None)
        if ds_org_id is None:
            ds_org = getattr(dataset, "organization", None)
            ds_org_id = getattr(ds_org, "id", ds_org)
        if not _same_id(ds_org_id, organization_id):
            raise DatasetAccessDeniedError(
                "Dataset not found in caller organization or workspace."
            )
        if workspace_id is not None:
            ds_ws_id = getattr(dataset, "workspace_id", None)
            if ds_ws_id is None:
                ds_ws = getattr(dataset, "workspace", None)
                ds_ws_id = getattr(ds_ws, "id", ds_ws)
            if ds_ws_id is not None:
                if not _same_id(ds_ws_id, workspace_id):
                    raise DatasetAccessDeniedError(
                        "Dataset not found in caller organization or workspace."
                    )
            elif not workspace_is_default:
                raise DatasetAccessDeniedError(
                    "Dataset not found in caller organization or workspace."
                )
        return dataset

    from django.db.models import Q

    from model_hub.models.develop_dataset import Dataset

    qs = Dataset.no_workspace_objects.filter(
        id=normalized_id,
        organization_id=organization_id,
        deleted=False,
    )
    if workspace_id is not None:
        if workspace_is_default:
            qs = qs.filter(
                Q(workspace_id=workspace_id)
                | Q(workspace__isnull=True)
                | Q(
                    workspace__is_default=True,
                    workspace__organization_id=organization_id,
                )
            )
        else:
            qs = qs.filter(workspace_id=workspace_id)

    dataset = qs.first()
    if dataset is None:
        raise DatasetAccessDeniedError(
            "Dataset not found in caller organization or workspace."
        )
    return dataset


_MISSING = object()
_MAX_INDEX_DIGITS = 18


def _parse_non_negative_index(raw: str) -> int | None:
    """Parse an ASCII non-negative sequence index without raising on huge integers."""
    if not raw or not (raw.isascii() and raw.isdigit()):
        return None
    if len(raw) > _MAX_INDEX_DIGITS:
        return None
    try:
        idx = int(raw)
    except (ValueError, OverflowError):
        return None
    if idx < 0 or idx > sys.maxsize:
        return None
    return idx


def _parse_nested_path_tokens(remainder: str) -> list[tuple[str, str | int]] | None:
    """Parse a nested suffix starting with ``.`` or ``[`` into path tokens."""
    tokens: list[tuple[str, str | int]] = []
    pos = 0
    length = len(remainder)

    while pos < length:
        ch = remainder[pos]
        if ch == ".":
            pos += 1
            start = pos
            while pos < length and remainder[pos] not in (".", "["):
                pos += 1
            segment = remainder[start:pos]
            if not segment:
                return None
            tokens.append(("key", segment))
        elif ch == "[":
            close_idx = remainder.find("]", pos + 1)
            if close_idx == -1:
                return None
            index_str = remainder[pos + 1 : close_idx]
            idx = _parse_non_negative_index(index_str)
            if idx is None:
                return None
            tokens.append(("index", idx))
            pos = close_idx + 1
            if pos < length and remainder[pos] not in (".", "["):
                return None
        else:
            return None

    return tokens if tokens else None


def _traverse_nested_tokens(
    root_value: Any,
    tokens: Sequence[tuple[str, str | int]],
) -> Any:
    """Traverse parsed path tokens inside ``root_value``, decoding JSON strings."""
    current: Any = root_value
    for kind, token in tokens:
        if isinstance(current, str):
            stripped = current.strip()
            if not stripped or stripped[0] not in ("{", "["):
                return _MISSING
            try:
                parsed = json.loads(stripped)
            except (ValueError, TypeError):
                return _MISSING
            if not isinstance(parsed, (Mapping, list)):
                return _MISSING
            current = parsed

        if kind == "index":
            if not isinstance(current, (list, tuple)) or not isinstance(token, int):
                return _MISSING
            if token < 0 or token >= len(current):
                return _MISSING
            current = current[token]
        else:
            if not isinstance(token, str):
                return _MISSING
            if isinstance(current, Mapping):
                if token not in current:
                    return _MISSING
                current = current[token]
            elif isinstance(current, (list, tuple)):
                idx = _parse_non_negative_index(token)
                if idx is None or idx >= len(current):
                    return _MISSING
                current = current[idx]
            else:
                return _MISSING

    return current


def _resolve_dataset_column_value(
    source_values: Mapping[str, Any],
    column_path: str,
) -> Any:
    """Resolve a flat column name or nested JSON path against ``source_values``."""
    if not column_path:
        return None

    if column_path in source_values:
        return source_values[column_path]

    candidate_roots = [
        key
        for key in source_values
        if key
        and len(key) < len(column_path)
        and column_path.startswith(key)
        and column_path[len(key)] in (".", "[")
    ]
    candidate_roots.sort(key=len, reverse=True)

    for root_key in candidate_roots:
        remainder = column_path[len(root_key) :]
        tokens = _parse_nested_path_tokens(remainder)
        if tokens is None:
            continue
        resolved = _traverse_nested_tokens(source_values[root_key], tokens)
        if resolved is not _MISSING:
            return resolved

    return None


def map_dataset_row_inputs(
    row_values: Mapping[str, Any],
    column_mapping: Mapping[str, str] | None,
) -> dict[str, Any]:
    """Map dataset row column values to evaluator input keys."""
    source_values = dict(row_values or {})
    if not column_mapping:
        return source_values

    mapped: dict[str, Any] = {}
    for input_key, column_path in column_mapping.items():
        mapped[input_key] = _resolve_dataset_column_value(source_values, column_path)
    return mapped


def _load_orm_dataset_rows(
    dataset: Any,
    *,
    dataset_version_id: str | None = None,
    row_ids: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    from model_hub.models.develop_dataset import Cell, Column, Row

    rows_qs = Row.no_workspace_objects.filter(dataset=dataset, deleted=False).order_by(
        "order", "id"
    )
    if row_ids is not None:
        rows_qs = rows_qs.filter(id__in=list(row_ids))
    rows = list(rows_qs)
    if not rows:
        return []

    columns_by_id = {
        str(col.id): col.name
        for col in Column.no_workspace_objects.filter(dataset=dataset, deleted=False)
    }
    row_pk_list = [row.id for row in rows]
    cells_by_row: dict[str, dict[str, Any]] = {str(row.id): {} for row in rows}
    for cell in Cell.no_workspace_objects.filter(
        dataset=dataset,
        row_id__in=row_pk_list,
        deleted=False,
    ).only("row_id", "column_id", "value"):
        col_name = columns_by_id.get(str(cell.column_id))
        if col_name:
            cells_by_row[str(cell.row_id)][col_name] = cell.value

    result = [
        {
            "id": str(row.id),
            "order": row.order,
            "values": cells_by_row.get(str(row.id), {}),
        }
        for row in rows
    ]
    if dataset_version_id:
        for item in result:
            item["dataset_version_id"] = dataset_version_id
    return result


def enumerate_dataset_rows(
    dataset: Any,
    *,
    dataset_version_id: str | None = None,
    row_ids: Sequence[str] | None = None,
    row_loader: Callable[..., list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Enumerate active rows for a dataset, optionally filtered to ``row_ids``."""
    loader = row_loader if row_loader is not None else _load_orm_dataset_rows
    loaded = list(
        loader(
            dataset,
            dataset_version_id=dataset_version_id,
            row_ids=list(row_ids) if row_ids is not None else None,
        )
    )
    if row_ids is None:
        return loaded

    by_id = {str(row["id"]): row for row in loaded if row and "id" in row}
    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_id in row_ids:
        key = str(raw_id)
        if key in by_id and key not in seen:
            seen.add(key)
            ordered.append(by_id[key])
    return ordered


def _progress_status(*, total: int, scored: int, failed: int, pending: int) -> str:
    if total == 0:
        return "completed"
    if pending == 0:
        if failed == 0:
            return "completed"
        if scored == 0:
            return "failed"
        return "completed_with_errors"
    if scored > 0 or failed > 0:
        return "running"
    return "pending"


def _read_ledger(filters: Mapping[str, Any]) -> dict[str, Any]:
    raw = filters.get(DATASET_PROGRESS_KEY)
    if not isinstance(raw, Mapping):
        return {
            "scored_row_ids": [],
            "failed_row_ids": [],
            "row_results": {},
            "total_rows": None,
            "last_run_at": None,
        }
    raw_row_results = raw.get("row_results")
    return {
        "scored_row_ids": [
            str(rid) for rid in (raw.get("scored_row_ids") or []) if rid is not None
        ],
        "failed_row_ids": [
            str(rid) for rid in (raw.get("failed_row_ids") or []) if rid is not None
        ],
        "row_results": (
            dict(raw_row_results) if isinstance(raw_row_results, Mapping) else {}
        ),
        "total_rows": raw.get("total_rows"),
        "last_run_at": raw.get("last_run_at"),
    }


def dataset_task_progress(
    task: Any,
    *,
    rows: Sequence[Mapping[str, Any]] | None = None,
    organization_id: Any = None,
    workspace_id: Any = None,
    workspace_is_default: bool = False,
    dataset_lookup: Callable[[str], Any] | None = None,
    row_loader: Callable[..., list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Compute progress metrics for a dataset-sourced EvalTask."""
    config = extract_dataset_source(task)
    if config is None:
        raise DatasetSourceError("Evaluation task does not have a dataset source.")

    filters = _filters_of(task)
    ledger = _read_ledger(filters)
    scored_set = set(ledger["scored_row_ids"])
    failed_set = set(ledger["failed_row_ids"]) - scored_set

    dataset_name = config.dataset_name
    target_row_ids: list[str] | None = None

    if rows is not None:
        if config.row_ids is not None:
            allowed = set(config.row_ids)
            target_row_ids = [
                str(r["id"]) for r in rows if str(r.get("id", "")) in allowed
            ]
        else:
            target_row_ids = [str(r["id"]) for r in rows if "id" in r]
    elif organization_id is not None:
        dataset = resolve_tenant_scoped_dataset(
            config.dataset_id,
            organization_id=organization_id,
            workspace_id=workspace_id,
            workspace_is_default=workspace_is_default,
            dataset_lookup=dataset_lookup,
        )
        dataset_name = dataset_name or getattr(dataset, "name", None)
        enumerated = enumerate_dataset_rows(
            dataset,
            dataset_version_id=config.dataset_version_id,
            row_ids=config.row_ids,
            row_loader=row_loader,
        )
        target_row_ids = [str(r["id"]) for r in enumerated]

    if target_row_ids is not None:
        target_set = set(target_row_ids)
        total_rows = len(target_set)
        scored_rows = len(scored_set & target_set)
        failed_rows = len(failed_set & target_set)
    else:
        known_total = ledger["total_rows"]
        if known_total is None and config.row_ids is not None:
            known_total = len(config.row_ids)
        total_rows = (
            int(known_total) if isinstance(known_total, int) and known_total >= 0 else 0
        )
        scored_rows = len(scored_set)
        failed_rows = len(failed_set)
        if total_rows < scored_rows + failed_rows:
            total_rows = scored_rows + failed_rows

    pending_rows = max(0, total_rows - scored_rows - failed_rows)
    completed_units = scored_rows + failed_rows
    percent_complete = (
        round(100.0 * completed_units / total_rows, 2) if total_rows > 0 else 0.0
    )
    status = _progress_status(
        total=total_rows,
        scored=scored_rows,
        failed=failed_rows,
        pending=pending_rows,
    )

    return {
        "source_type": SOURCE_TYPE_DATASET,
        "dataset_id": config.dataset_id,
        "dataset_name": dataset_name,
        "dataset_version_id": config.dataset_version_id,
        "column_mapping": dict(config.column_mapping),
        "total_rows": total_rows,
        "scored_rows": scored_rows,
        "failed_rows": failed_rows,
        "pending_rows": pending_rows,
        "percent_complete": percent_complete,
        "status": status,
        "last_run_at": ledger["last_run_at"],
    }


def ensure_dataset_task(task: Any) -> DatasetSourceConfig:
    """Refuse tasks that dataset scoring must not touch."""
    from tracer.models.eval_task import RunType

    config = extract_dataset_source(task)
    if config is None:
        raise DatasetSourceError("Evaluation task does not have a dataset source.")
    if getattr(task, "run_type", None) == RunType.CONTINUOUS:
        raise DatasetSourceError(
            "A continuous Observe eval task cannot be run on a dataset."
        )
    return config


def _default_persist_task(task: Any) -> None:
    if hasattr(task, "save") and callable(task.save):
        try:
            task.save(update_fields=["filters", "status", "last_run"])
        except TypeError:
            task.save()


def score_dataset_for_task(
    task: Any,
    *,
    organization_id: Any,
    workspace_id: Any = None,
    workspace_is_default: bool = False,
    row_ids: Sequence[str] | None = None,
    force_rescore: bool = False,
    scorer: Callable[..., dict[str, Any]] | None = None,
    dataset_lookup: Callable[[str], Any] | None = None,
    row_loader: Callable[..., list[dict[str, Any]]] | None = None,
    persist_task: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Score dataset rows for a dataset-sourced EvalTask idempotently.

    - Enforces caller organization & workspace isolation before reading rows.
    - Skips rows already recorded in ``scored_row_ids`` unless ``force_rescore``.
    - Retries previously failed rows and promotes them to scored on recovery.
    - Persists updated progress inside ``task.filters["dataset_progress"]`` (0 migrations).
    """
    config = ensure_dataset_task(task)

    dataset = resolve_tenant_scoped_dataset(
        config.dataset_id,
        organization_id=organization_id,
        workspace_id=workspace_id,
        workspace_is_default=workspace_is_default,
        dataset_lookup=dataset_lookup,
    )

    scoped_row_ids = list(row_ids) if row_ids is not None else config.row_ids
    rows = enumerate_dataset_rows(
        dataset,
        dataset_version_id=config.dataset_version_id,
        row_ids=scoped_row_ids,
        row_loader=row_loader,
    )

    if scorer is None:
        # TODO: wire the task's eval configs into a row scorer.
        return {
            **dataset_task_progress(task, rows=rows),
            "newly_scored_rows": 0,
            "newly_failed_rows": 0,
            "skipped_existing_rows": 0,
            "dispatched_rows": 0,
        }

    filters = _filters_of(task)
    ledger = _read_ledger(filters)
    scored_set = set(ledger["scored_row_ids"])
    failed_set = set(ledger["failed_row_ids"]) - scored_set
    row_results = dict(ledger["row_results"])

    if force_rescore:
        target_ids = {str(r["id"]) for r in rows}
        scored_set -= target_ids
        failed_set -= target_ids

    active_scorer = scorer
    newly_scored = 0
    newly_failed = 0
    skipped_existing = 0

    for row in rows:
        row_id = str(row["id"])
        if not force_rescore and row_id in scored_set:
            skipped_existing += 1
            continue

        mapped_inputs = map_dataset_row_inputs(
            row.get("values") or {},
            config.column_mapping,
        )
        try:
            eval_result = active_scorer(
                task=task,
                dataset=dataset,
                row_id=row_id,
                inputs=mapped_inputs,
                raw_row=row,
            )
            scored_set.add(row_id)
            failed_set.discard(row_id)
            row_results[row_id] = {
                "status": "scored",
                "result": eval_result
                if isinstance(eval_result, dict)
                else {"value": eval_result},
            }
            newly_scored += 1
        except Exception as exc:  # noqa: BLE001 - isolate per-row scorer failures so remaining rows still run
            failed_set.add(row_id)
            scored_set.discard(row_id)
            row_results[row_id] = {
                "status": "failed",
                "error": str(exc)[:_MAX_ERROR_CHARS],
            }
            newly_failed += 1

    now_dt = datetime.now(UTC)
    now_iso = now_dt.isoformat()
    updated_filters = dict(filters)
    if not updated_filters.get("dataset_name") and getattr(dataset, "name", None):
        updated_filters["dataset_name"] = str(dataset.name)[:255]
    updated_filters[DATASET_PROGRESS_KEY] = {
        "scored_row_ids": sorted(scored_set),
        "failed_row_ids": sorted(failed_set),
        "row_results": row_results,
        "total_rows": len(rows),
        "last_run_at": now_iso,
    }
    task.filters = updated_filters

    progress = dataset_task_progress(task, rows=rows)
    if progress["status"] == "failed":
        task.status = "failed"
    elif progress["status"] in ("completed", "completed_with_errors"):
        task.status = "completed"
    else:
        task.status = "running"
    task.last_run = now_dt

    saver = persist_task if persist_task is not None else _default_persist_task
    saver(task)

    return {
        **progress,
        "newly_scored_rows": newly_scored,
        "newly_failed_rows": newly_failed,
        "skipped_existing_rows": skipped_existing,
        "dispatched_rows": newly_scored + newly_failed,
    }


def resolve_dataset_task_project(request: Any, project_id: str | None = None) -> Any:
    """Resolve the workspace-scoped host Project for a dataset-backed eval task."""
    from tfc.utils.tenant_scope import caller_organization
    from tracer.utils.workspace_scope import request_project_queryset

    organization = caller_organization(request)
    if organization is None:
        return None
    qs = request_project_queryset(request, organization=organization)
    if project_id:
        return qs.filter(id=project_id).first()
    return qs.order_by("created_at").first()


def unique_eval_config_name(project: Any, name: Any) -> Any:
    """Return a non-colliding CustomEvalConfig name within ``project``."""
    if not isinstance(name, str) or not name.strip():
        return name

    from tracer.models.custom_eval_config import CustomEvalConfig

    base = name[:240]
    taken = set(
        CustomEvalConfig.no_workspace_objects.filter(
            project=project, deleted=False
        ).values_list("name", flat=True)
    )
    if base not in taken:
        return base
    suffix = 2
    while f"{base} ({suffix})" in taken:
        suffix += 1
    return f"{base} ({suffix})"
