"""Tenant-scoped filtering, grouping, facets and folder summaries for datasets."""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime, time
from typing import Any

from django.db.models import Count, Exists, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from django.utils.dateparse import parse_date, parse_datetime

from model_hub.constants import MAX_PAGE_SIZE
from model_hub.db_routing import DATABASE_FOR_DATASET_LIST
from model_hub.models.choices import DatasetSourceChoices
from model_hub.models.dataset_stars import DatasetStar
from model_hub.models.develop_dataset import Column, Row
from model_hub.models.experiments import ExperimentDatasetTable, ExperimentsTable
from model_hub.models.optimize_dataset import OptimizeDataset
from model_hub.services.dataset_agents import attachment_readback
from model_hub.services.dataset_metadata import METADATA_KEY_RE
from model_hub.views.develop_dataset import (
    _request_dataset_queryset,
    _request_organization,
    _request_workspace_filter,
)
from tfc.utils.default_on import on_unless_turned_off

METADATA_PREFIX = "metadata."
QUICK_TEST_KIND = "quick_test"
MAX_FILTER_CONDITIONS = 32
MAX_FILTER_VALUES = 64

KIND_LABELS = {
    "rows": "Rows",
    "task_suite": "Task suite",
    "scenarios": "Voice scenarios",
    "conversations": "Sessions",
}

OP_WORDS = {
    "equals": "is",
    "not_equals": "is not",
    "in": "is any of",
    "not_in": "is none of",
    "contains": "contains",
    "not_contains": "does not contain",
    "starts_with": "starts with",
    "ends_with": "ends with",
    "less_than": "less than",
    "greater_than": "greater than",
    "less_than_or_equal": "at most",
    "greater_than_or_equal": "at least",
    "between": "between",
    "not_between": "not between",
    "is_null": "is empty",
    "is_not_null": "is set",
}

NO_VALUE_OPS = frozenset({"is_null", "is_not_null"})
LIST_OPS = frozenset({"in", "not_in"})
RANGE_OPS = frozenset({"between", "not_between"})

ALLOWED_OPS = {
    "text": frozenset(
        {
            "equals",
            "not_equals",
            "in",
            "not_in",
            "contains",
            "not_contains",
            "starts_with",
            "ends_with",
            "is_null",
            "is_not_null",
        }
    ),
    "folder": frozenset(
        {
            "equals",
            "not_equals",
            "starts_with",
            "in",
            "not_in",
            "is_null",
            "is_not_null",
        }
    ),
    "categorical": frozenset(
        {
            "equals",
            "not_equals",
            "in",
            "not_in",
            "contains",
            "not_contains",
            "is_null",
            "is_not_null",
        }
    ),
    "number": frozenset(
        {
            "equals",
            "not_equals",
            "greater_than",
            "greater_than_or_equal",
            "less_than",
            "less_than_or_equal",
            "between",
            "not_between",
            "is_null",
            "is_not_null",
        }
    ),
    "datetime": frozenset(
        {
            "equals",
            "not_equals",
            "greater_than",
            "greater_than_or_equal",
            "less_than",
            "less_than_or_equal",
            "between",
            "not_between",
            "is_null",
            "is_not_null",
        }
    ),
    "boolean": frozenset({"equals", "not_equals", "is_null", "is_not_null"}),
}

QUALITY_FIELDS = {
    "last_pass": "Last pass",
    "delta_vs_baseline": "Δ vs baseline",
}


@dataclass(frozen=True)
class FieldSpec:
    id: str
    label: str
    word: str
    field_type: str
    multi: bool = False
    groupable: bool = False
    metadata: bool = False


ANSWERED_FIELDS = (
    FieldSpec("name", "Name", "name", "text"),
    FieldSpec("kind", "Kind", "kind", "categorical", groupable=True),
    FieldSpec("source", "Source", "source", "categorical", groupable=True),
    FieldSpec("owner", "Owner", "owner", "categorical", groupable=True),
    FieldSpec("tag", "Tag", "tag", "categorical", multi=True, groupable=True),
    FieldSpec("folder", "Folder", "folder", "folder", groupable=True),
    FieldSpec("agent", "Agent", "agent", "categorical", multi=True, groupable=True),
    FieldSpec("starred", "Starred", "starred", "boolean"),
    FieldSpec("rows", "Rows", "rows", "number"),
    FieldSpec("experiments", "Experiments", "experiments", "number"),
    FieldSpec("updated", "Updated", "updated", "datetime"),
    FieldSpec("created", "Created", "created", "datetime"),
    FieldSpec("baseline", "Baseline", "baseline", "number"),
    FieldSpec("best", "Best", "best", "number"),
)

FIXED_FIELDS = {spec.id: spec for spec in ANSWERED_FIELDS}

SORT_COLUMNS = {
    "name",
    "number_of_datapoints",
    "number_of_experiments",
    "number_of_optimisations",
    "derived_datasets",
    "derived_datasets_count",
    "created_at",
    "updated_at",
}


def _without_quick_tests(queryset, prefix=""):
    """Drop quick-test hosts from an experiment queryset (NULL-safe)."""
    path = f"{prefix}run_metadata__kind"
    return queryset.filter(
        Q(**{f"{path}__isnull": True}) | ~Q(**{path: QUICK_TEST_KIND})
    )


class DatasetQueryError(ValueError):
    """A query parameter cannot be answered; its message is user-facing."""


@dataclass(frozen=True)
class _Entry:
    dataset: Any
    row: dict[str, Any]
    metadata: dict[str, Any]
    tags: list[str]
    kind: str
    source: str
    owner_name: str | None
    folder_path: str
    agent_ids: list[str]
    agents: list[dict[str, str]]
    starred: bool
    created_at: datetime | None
    updated_at: datetime | None
    has_matching_column: bool


def unknown_field_sentence(field_id: Any) -> str:
    words = ", ".join(spec.word for spec in ANSWERED_FIELDS)
    return f"Unknown field “{field_id}”. Fields: {words}, metadata.<key>."


def _normalize_folder(path: Any) -> str:
    raw = str(path or "").strip()
    if not raw:
        return ""
    return "/".join(segment.strip() for segment in raw.strip("/").split("/"))


def _kind_label(value: str) -> str:
    return KIND_LABELS.get(value, value)


def _source_label(value: str) -> str:
    return value[:1].upper() + value[1:] if value else ""


def _as_utc(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _parse_number(value: Any) -> float | None:
    if isinstance(value, bool) or value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return num if math.isfinite(num) else None


def _parse_date_bounds(value: Any) -> tuple[datetime, datetime] | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if len(text) == 10:
        parsed_day = parse_date(text)
        if parsed_day is not None:
            return (
                datetime.combine(parsed_day, time.min, tzinfo=UTC),
                datetime.combine(parsed_day, time.max, tzinfo=UTC),
            )
    parsed_dt = parse_datetime(text)
    if parsed_dt is not None:
        utc_dt = (
            parsed_dt.replace(tzinfo=UTC)
            if parsed_dt.tzinfo is None
            else parsed_dt.astimezone(UTC)
        )
        return (utc_dt, utc_dt)
    parsed_day = parse_date(text)
    if parsed_day is not None:
        return (
            datetime.combine(parsed_day, time.min, tzinfo=UTC),
            datetime.combine(parsed_day, time.max, tzinfo=UTC),
        )
    return None


def _metadata_field_type(values: list[Any]) -> str:
    seen = [v for v in values if v is not None]
    if seen and all(isinstance(v, bool) for v in seen):
        return "boolean"
    if seen and all(
        isinstance(v, (int, float)) and not isinstance(v, bool) for v in seen
    ):
        return "number"
    return "categorical"


def _compute_metadata_types(entries: list[_Entry]) -> dict[str, str]:
    values_by_key: dict[str, list[Any]] = {}
    for entry in entries:
        for key, value in entry.metadata.items():
            values_by_key.setdefault(key, []).append(value)
    return {
        key: _metadata_field_type(values_by_key[key]) for key in sorted(values_by_key)
    }


def _resolve_field(
    field_id: Any,
    metadata_types: dict[str, str],
    *,
    action: str,
    hint_type: str | None = None,
) -> FieldSpec:
    if not isinstance(field_id, str) or not field_id:
        raise DatasetQueryError(unknown_field_sentence(field_id))
    if field_id in QUALITY_FIELDS:
        label = QUALITY_FIELDS[field_id]
        raise DatasetQueryError(f"{action} by {label} isn't supported by this list.")
    if field_id in FIXED_FIELDS:
        return FIXED_FIELDS[field_id]
    if field_id.startswith(METADATA_PREFIX):
        key = field_id[len(METADATA_PREFIX) :]
        if METADATA_KEY_RE.fullmatch(key):
            field_type = metadata_types.get(key)
            if field_type is None:
                field_type = (
                    hint_type
                    if hint_type in {"number", "boolean", "categorical", "text"}
                    else "categorical"
                )
            return FieldSpec(
                id=field_id,
                label=key,
                word=field_id,
                field_type=field_type,
                groupable=True,
                metadata=True,
            )
    raise DatasetQueryError(unknown_field_sentence(field_id))


def _op_word(field: FieldSpec, op: str) -> str:
    if field.field_type == "folder":
        if op == "starts_with":
            return "is under"
        if op == "is_null":
            return "is empty"
    if field.field_type == "datetime":
        if op == "greater_than":
            return "after"
        if op == "less_than":
            return "before"
    return OP_WORDS.get(op, op)


def _parse_filters(
    raw_filters: str | None, metadata_types: dict[str, str]
) -> list[tuple[FieldSpec, str, Any]]:
    text = (raw_filters or "").strip()
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except (TypeError, ValueError) as exc:
        raise DatasetQueryError("The filter is not readable.") from exc
    if not isinstance(parsed, list):
        raise DatasetQueryError("Filters must be a list of conditions.")
    if len(parsed) > MAX_FILTER_CONDITIONS:
        raise DatasetQueryError(
            f"Too many filter conditions ({MAX_FILTER_CONDITIONS} at most)."
        )

    conditions: list[tuple[FieldSpec, str, Any]] = []
    for item in parsed:
        if not isinstance(item, dict):
            raise DatasetQueryError("Each filter condition must be an object.")
        config = item.get("filter_config")
        if not isinstance(config, dict):
            raise DatasetQueryError("Each filter condition needs a filter_config.")
        hint_type = config.get("filter_type")
        field = _resolve_field(
            item.get("column_id"),
            metadata_types,
            action="Filtering",
            hint_type=hint_type if isinstance(hint_type, str) else None,
        )
        op = config.get("filter_op")
        if not isinstance(op, str) or op not in ALLOWED_OPS[field.field_type]:
            op_label = OP_WORDS.get(op, op) if isinstance(op, str) else op
            raise DatasetQueryError(
                f"“{op_label}” is not an operator for {field.label}."
            )
        value = config.get("filter_value")
        word = _op_word(field, op)
        if op in NO_VALUE_OPS:
            validated_value: Any = None
        elif op in LIST_OPS:
            if not isinstance(value, list) or len(value) == 0:
                raise DatasetQueryError(
                    f"“{word}” needs at least one value for {field.label}."
                )
            if len(value) > MAX_FILTER_VALUES:
                raise DatasetQueryError(
                    f"“{word}” takes at most {MAX_FILTER_VALUES} values for {field.label}."
                )
            validated_value = value
        elif op in RANGE_OPS:
            if not isinstance(value, list) or len(value) != 2:
                raise DatasetQueryError(f"“{word}” needs two values for {field.label}.")
            if field.field_type == "number":
                lo, hi = _parse_number(value[0]), _parse_number(value[1])
                if lo is None or hi is None:
                    raise DatasetQueryError(
                        f"“{word}” needs two numbers for {field.label}."
                    )
                validated_value = (lo, hi)
            else:
                lo_bounds = _parse_date_bounds(value[0])
                hi_bounds = _parse_date_bounds(value[1])
                if lo_bounds is None or hi_bounds is None:
                    raise DatasetQueryError(
                        f"“{word}” needs two dates for {field.label}."
                    )
                validated_value = (lo_bounds[0], hi_bounds[1])
        elif field.field_type == "number":
            num = _parse_number(value)
            if num is None:
                raise DatasetQueryError(f"“{word}” needs a number for {field.label}.")
            validated_value = num
        elif field.field_type == "datetime":
            bounds = _parse_date_bounds(value)
            if bounds is None:
                raise DatasetQueryError(f"“{word}” needs a date for {field.label}.")
            validated_value = bounds
        elif field.field_type == "boolean":
            if not isinstance(value, bool):
                raise DatasetQueryError(
                    f"“{word}” needs true or false for {field.label}."
                )
            validated_value = value
        elif field.field_type in {"text", "folder"}:
            if value is None or str(value).strip() == "":
                raise DatasetQueryError(f"“{word}” needs a value for {field.label}.")
            validated_value = (
                _normalize_folder(value) if field.field_type == "folder" else str(value)
            )
        else:
            if value is None or str(value) == "":
                raise DatasetQueryError(f"“{word}” needs a value for {field.label}.")
            validated_value = value
        conditions.append((field, op, validated_value))
    return conditions


def _resolve_group_by(
    group_by: str | None, metadata_types: dict[str, str]
) -> FieldSpec | None:
    raw = (group_by or "").strip()
    if not raw:
        return None
    field = _resolve_field(raw, metadata_types, action="Grouping")
    if not field.groupable:
        raise DatasetQueryError(
            f"Grouping by {field.label} isn't supported by this list."
        )
    return field


def _entry_field_value(entry: _Entry, field: FieldSpec) -> Any:
    if field.metadata:
        return entry.metadata.get(field.label)
    if field.id == "name":
        return entry.dataset.name
    if field.id == "kind":
        return entry.kind
    if field.id == "source":
        return entry.source
    if field.id == "owner":
        return entry.owner_name
    if field.id == "tag":
        return entry.tags
    if field.id == "folder":
        return entry.folder_path
    if field.id == "agent":
        return entry.agent_ids
    if field.id == "starred":
        return entry.starred
    if field.id == "rows":
        return entry.dataset.number_of_datapoints
    if field.id == "experiments":
        return entry.dataset.number_of_experiments
    if field.id == "updated":
        return entry.updated_at
    if field.id == "created":
        return entry.created_at
    if field.id in {"baseline", "best"}:
        return None
    return None


def _eval_condition(
    entry: _Entry, field: FieldSpec, op: str, target: Any
) -> tuple[bool, bool]:
    """Return ``(matched, left_out_for_missing_value)`` for one condition."""
    value = _entry_field_value(entry, field)

    if field.field_type == "folder":
        folder_val = _normalize_folder(value)
        if op == "is_null":
            return (folder_val == "", False)
        if op == "is_not_null":
            return (folder_val != "", False)
        if op == "equals":
            return (folder_val == target, False)
        if op == "not_equals":
            return (folder_val != target, False)
        if op == "starts_with":
            if not target:
                return (True, False)
            return (
                folder_val == target or folder_val.startswith(f"{target}/"),
                False,
            )
        targets = {_normalize_folder(v) for v in target}
        if op == "in":
            return (folder_val in targets, False)
        return (folder_val not in targets, False)

    if field.field_type == "text":
        text_val = "" if value is None else str(value)
        if op == "is_null":
            return (value is None or text_val == "", False)
        if op == "is_not_null":
            return (value is not None and text_val != "", False)
        low = text_val.lower()
        if op == "contains":
            return (str(target).lower() in low, False)
        if op == "not_contains":
            return (str(target).lower() not in low, False)
        if op == "equals":
            return (low == str(target).lower(), False)
        if op == "not_equals":
            return (low != str(target).lower(), False)
        if op == "starts_with":
            return (low.startswith(str(target).lower()), False)
        if op == "ends_with":
            return (low.endswith(str(target).lower()), False)
        targets = {str(v).lower() for v in target}
        if op == "in":
            return (low in targets, False)
        return (low not in targets, False)

    if field.field_type == "categorical":
        if field.multi:
            values = [str(v) for v in (value or [])]
            if op == "is_null":
                return (len(values) == 0, False)
            if op == "is_not_null":
                return (len(values) > 0, False)
            if op == "in":
                targets = {str(v) for v in target}
                return (any(v in targets for v in values), False)
            if op == "not_in":
                targets = {str(v) for v in target}
                return (not any(v in targets for v in values), False)
            if op == "equals":
                return (str(target) in values, False)
            if op == "not_equals":
                return (str(target) not in values, False)
            needle = str(target).lower()
            if op == "contains":
                return (any(needle in v.lower() for v in values), False)
            return (not any(needle in v.lower() for v in values), False)

        is_empty = value is None or value == ""
        if op == "is_null":
            return (is_empty, False)
        if op == "is_not_null":
            return (not is_empty, False)
        to_str = _meta_label if field.metadata else str
        str_val = "" if is_empty else to_str(value)
        if op == "in":
            targets = {to_str(v) for v in target}
            return (not is_empty and str_val in targets, False)
        if op == "not_in":
            targets = {to_str(v) for v in target}
            return (is_empty or str_val not in targets, False)
        if op == "equals":
            return (not is_empty and str_val == to_str(target), False)
        if op == "not_equals":
            return (is_empty or str_val != to_str(target), False)
        needle = to_str(target).lower()
        if op == "contains":
            return (not is_empty and needle in str_val.lower(), False)
        return (is_empty or needle not in str_val.lower(), False)

    if field.field_type == "boolean":
        if op == "is_null":
            return (value is None, False)
        if op == "is_not_null":
            return (value is not None, False)
        if value is None or not isinstance(value, bool):
            return (False, True)
        if op == "equals":
            return (value is target, False)
        return (value is not target, False)

    if field.field_type == "number":
        num_val = _parse_number(value)
        if op == "is_null":
            return (num_val is None, False)
        if op == "is_not_null":
            return (num_val is not None, False)
        if num_val is None:
            return (False, True)
        if op == "equals":
            return (num_val == target, False)
        if op == "not_equals":
            return (num_val != target, False)
        if op == "less_than":
            return (num_val < target, False)
        if op == "less_than_or_equal":
            return (num_val <= target, False)
        if op == "greater_than":
            return (num_val > target, False)
        if op == "greater_than_or_equal":
            return (num_val >= target, False)
        lo, hi = target
        in_range = lo <= num_val <= hi
        return (in_range if op == "between" else not in_range, False)

    # datetime
    dt_val = _as_utc(value) if isinstance(value, datetime) else None
    if op == "is_null":
        return (dt_val is None, False)
    if op == "is_not_null":
        return (dt_val is not None, False)
    if dt_val is None:
        return (False, True)
    if op in RANGE_OPS:
        lo, hi = target
        in_range = lo <= dt_val <= hi
        return (in_range if op == "between" else not in_range, False)
    start, end = target
    if op == "equals":
        return (start <= dt_val <= end, False)
    if op == "not_equals":
        return (not (start <= dt_val <= end), False)
    if op == "greater_than":
        return (dt_val > end, False)
    if op == "greater_than_or_equal":
        return (dt_val >= start, False)
    if op == "less_than":
        return (dt_val < start, False)
    return (dt_val <= end, False)


def _matches_search(entry: _Entry, needle: str) -> bool:
    if needle in (entry.dataset.name or "").lower():
        return True
    if needle in (entry.dataset.description or "").lower():
        return True
    if any(needle in tag.lower() for tag in entry.tags):
        return True
    return entry.has_matching_column


def _parse_sort(raw_sort: str | None) -> list[tuple[str, bool]]:
    if not raw_sort:
        return []
    try:
        parsed = json.loads(raw_sort)
    except (TypeError, ValueError):
        return []
    if not isinstance(parsed, list):
        return []
    specs: list[tuple[str, bool]] = []
    for item in parsed:
        if not isinstance(item, dict):
            continue
        col = item.get("column_id")
        if col in SORT_COLUMNS:
            specs.append((col, item.get("type", "ascending") == "descending"))
    return specs


def _sort_key(entry: _Entry, column: str) -> Any:
    if column == "name":
        name = entry.dataset.name or ""
        return (name.lower(), name)
    if column == "number_of_datapoints":
        return entry.dataset.number_of_datapoints
    if column == "number_of_experiments":
        return entry.dataset.number_of_experiments
    if column == "number_of_optimisations":
        return entry.dataset.number_of_optimisations
    if column in {"derived_datasets", "derived_datasets_count"}:
        return entry.dataset.derived_datasets_count
    epoch = datetime.min.replace(tzinfo=UTC)
    if column == "updated_at":
        return entry.updated_at or epoch
    return entry.created_at or epoch


def _sort_entries(
    entries: list[_Entry],
    sort_specs: list[tuple[str, bool]],
    *,
    starred_first: bool,
) -> list[_Entry]:
    ordered = list(entries)
    ordered.sort(key=lambda entry: str(entry.dataset.id))
    effective = sort_specs or [("created_at", True)]
    for column, descending in reversed(effective):
        ordered.sort(key=lambda entry: _sort_key(entry, column), reverse=descending)
    if starred_first:
        ordered.sort(key=lambda entry: entry.starred, reverse=True)
    return ordered


def _meta_label(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _group_buckets(entry: _Entry, field: FieldSpec) -> list[tuple[str, str]]:
    if field.metadata:
        value = entry.metadata.get(field.label)
        if value is None or value == "":
            return [("", f"No {field.label}")]
        text = _meta_label(value)
        return [(text, text)]
    if field.id == "kind":
        return (
            [(entry.kind, _kind_label(entry.kind))] if entry.kind else [("", "No kind")]
        )
    if field.id == "source":
        return (
            [(entry.source, _source_label(entry.source))]
            if entry.source
            else [("", "No source")]
        )
    if field.id == "owner":
        return (
            [(entry.owner_name, entry.owner_name)]
            if entry.owner_name
            else [("", "No owner")]
        )
    if field.id == "tag":
        unique = [tag for tag in dict.fromkeys(entry.tags) if tag]
        return [(tag, tag) for tag in unique] if unique else [("", "No tag")]
    if field.id == "folder":
        return (
            [(entry.folder_path, entry.folder_path)]
            if entry.folder_path
            else [("", "No folder")]
        )
    if field.id == "agent":
        if not entry.agents:
            return [("", "No agent")]
        return [
            (agent["id"], agent["name"] or "Unnamed agent") for agent in entry.agents
        ]
    return [("", f"No {field.word}")]


def _build_groups(
    entries: list[_Entry], field: FieldSpec, page_size: int
) -> list[dict[str, Any]]:
    buckets: dict[str, tuple[str, list[_Entry]]] = {}
    for entry in entries:
        for key, label in _group_buckets(entry, field):
            if key not in buckets:
                buckets[key] = (label, [])
            buckets[key][1].append(entry)

    ordered_keys = sorted(
        buckets,
        key=lambda key: (
            key == "",
            -len(buckets[key][1]),
            buckets[key][0].lower(),
            key,
        ),
    )
    return [
        {
            "key": key,
            "label": buckets[key][0],
            "count": len(buckets[key][1]),
            "below_baseline": 0,
            "datasets": [entry.row for entry in buckets[key][1][:page_size]],
        }
        for key in ordered_keys
    ]


def _build_folders(entries: list[_Entry]) -> list[dict[str, Any]]:
    own_counts: dict[str, int] = {}
    subtree_totals: dict[str, int] = {}
    for entry in entries:
        path = _normalize_folder(entry.folder_path)
        if not path:
            continue
        segments = path.split("/")
        for depth in range(1, len(segments) + 1):
            ancestor = "/".join(segments[:depth])
            subtree_totals[ancestor] = subtree_totals.get(ancestor, 0) + 1
            own_counts.setdefault(ancestor, 0)
        own_counts[path] = own_counts.get(path, 0) + 1
    return [
        {"path": path, "count": own_counts[path], "total": subtree_totals[path]}
        for path in sorted(subtree_totals)
    ]


def _sorted_facet_entries(
    counts: dict[Any, tuple[Any, str, int]],
) -> list[dict[str, Any]]:
    return [
        {"value": value, "label": label, "count": count}
        for value, label, count in sorted(
            counts.values(),
            key=lambda item: (-item[2], item[1].lower(), str(item[0])),
        )
    ]


def _build_facets(entries: list[_Entry]) -> dict[str, Any]:
    kind_counts: dict[str, tuple[str, str, int]] = {}
    source_counts: dict[str, tuple[str, str, int]] = {}
    owner_counts: dict[str, tuple[str, str, int]] = {}
    tag_counts: dict[str, tuple[str, str, int]] = {}
    agent_counts: dict[str, tuple[str, str, int]] = {}
    starred_true = 0
    starred_false = 0
    meta_counts: dict[str, dict[tuple[bool, Any], tuple[Any, str, int]]] = {}

    for entry in entries:
        if entry.kind:
            prev = kind_counts.get(entry.kind)
            kind_counts[entry.kind] = (
                entry.kind,
                _kind_label(entry.kind),
                (prev[2] if prev else 0) + 1,
            )
        if entry.source:
            prev = source_counts.get(entry.source)
            source_counts[entry.source] = (
                entry.source,
                _source_label(entry.source),
                (prev[2] if prev else 0) + 1,
            )
        if entry.owner_name:
            prev = owner_counts.get(entry.owner_name)
            owner_counts[entry.owner_name] = (
                entry.owner_name,
                entry.owner_name,
                (prev[2] if prev else 0) + 1,
            )
        for tag in dict.fromkeys(entry.tags):
            if not tag:
                continue
            prev = tag_counts.get(tag)
            tag_counts[tag] = (tag, tag, (prev[2] if prev else 0) + 1)
        for agent in entry.agents:
            aid = agent["id"]
            label = agent["name"] or "Unnamed agent"
            prev = agent_counts.get(aid)
            agent_counts[aid] = (aid, label, (prev[2] if prev else 0) + 1)
        if entry.starred:
            starred_true += 1
        else:
            starred_false += 1
        for key, value in entry.metadata.items():
            if value is None or value == "" or isinstance(value, (dict, list)):
                continue
            bucket = meta_counts.setdefault(key, {})
            compound = (isinstance(value, bool), value)
            prev = bucket.get(compound)
            bucket[compound] = (
                value,
                _meta_label(value),
                (prev[2] if prev else 0) + 1,
            )

    starred_entries = []
    if starred_true:
        starred_entries.append({"value": True, "label": "true", "count": starred_true})
    if starred_false:
        starred_entries.append(
            {"value": False, "label": "false", "count": starred_false}
        )

    metadata_facets = {
        key: _sorted_facet_entries(meta_counts[key]) for key in sorted(meta_counts)
    }
    facets: dict[str, Any] = {
        "kind": _sorted_facet_entries(kind_counts),
        "source": _sorted_facet_entries(source_counts),
        "owner": _sorted_facet_entries(owner_counts),
        "tag": _sorted_facet_entries(tag_counts),
        "agent": _sorted_facet_entries(agent_counts),
        "starred": starred_entries,
        "metadata": metadata_facets,
    }
    for key, options in metadata_facets.items():
        facets[f"{METADATA_PREFIX}{key}"] = options
    return facets


def _serialize_row(
    dataset: Any,
    attachment: dict[str, Any],
    *,
    columns_enabled: bool,
) -> dict[str, Any]:
    metadata = dict(dataset.metadata) if isinstance(dataset.metadata, dict) else {}
    tags = list(dataset.tags) if isinstance(dataset.tags, list) else []
    row = {
        "id": str(dataset.id),
        "name": dataset.name,
        "description": dataset.description or "",
        "tags": tags,
        "metadata": metadata,
        "kind": metadata.get("kind") or "rows",
        "starred": bool(dataset.starred),
        **attachment,
        "folder": dataset.folder.path if dataset.folder_id else "",
        "folder_id": str(dataset.folder_id) if dataset.folder_id else None,
        "number_of_datapoints": dataset.number_of_datapoints,
        "number_of_experiments": dataset.number_of_experiments,
        "number_of_optimisations": dataset.number_of_optimisations,
        "derived_datasets": dataset.derived_datasets_count,
        "created_at": dataset.created_at.strftime("%Y-%m-%d %H:%M"),
        "dataset_type": dataset.model_type,
    }
    if columns_enabled:
        row.update(
            {
                "created_by": str(dataset.user_id) if dataset.user_id else None,
                "created_by_name": dataset.user.name if dataset.user_id else None,
                "source": dataset.source,
                "updated_at": dataset.updated_at.isoformat(),
            }
        )
    return row


def query_datasets(request, params: dict[str, Any]) -> dict[str, Any]:
    """Filter, group, facet and paginate datasets visible to ``request``."""
    page = max(0, int(params.get("page", 0)))
    page_size = max(1, min(int(params.get("page_size", 25)), MAX_PAGE_SIZE))
    search_text = (params.get("search_text") or "").strip()
    starred_first = bool(params.get("starred_first", True))
    columns_enabled = on_unless_turned_off("DATASET_LIST_COLUMNS_ENABLED")

    organization = _request_organization(request)
    if organization is None:
        all_datasets: list[Any] = []
    else:
        queryset = (
            _request_dataset_queryset(request)
            .using(DATABASE_FOR_DATASET_LIST)
            .filter(
                _request_workspace_filter(request),
                organization=organization,
                deleted=False,
                source__in=[
                    DatasetSourceChoices.DEMO.value,
                    DatasetSourceChoices.BUILD.value,
                    DatasetSourceChoices.OBSERVE.value,
                ],
            )
            .exclude(scenarios__isnull=False)
            .select_related("folder", "user")
            .annotate(
                number_of_datapoints=Coalesce(
                    Subquery(
                        Row.objects.filter(dataset=OuterRef("pk"), deleted=False)
                        .values("dataset")
                        .annotate(count=Count("id"))
                        .values("count")[:1]
                    ),
                    Value(0),
                ),
                number_of_experiments=Coalesce(
                    Subquery(
                        _without_quick_tests(
                            ExperimentsTable.objects.filter(
                                dataset=OuterRef("pk"), deleted=False
                            )
                        )
                        .values("dataset")
                        .annotate(count=Count("id"))
                        .values("count")[:1]
                    ),
                    Value(0),
                ),
                number_of_optimisations=Coalesce(
                    Subquery(
                        OptimizeDataset.objects.filter(
                            column__dataset=OuterRef("pk"), deleted=False
                        )
                        .values("column__dataset")
                        .annotate(count=Count("id"))
                        .values("count")[:1]
                    ),
                    Value(0),
                ),
                derived_datasets_count=Coalesce(
                    Subquery(
                        _without_quick_tests(
                            ExperimentDatasetTable.objects.filter(
                                experiment__dataset=OuterRef("pk"),
                                experiment__deleted=False,
                                deleted=False,
                            ),
                            prefix="experiment__",
                        )
                        .values("experiment__dataset")
                        .annotate(count=Count("id", distinct=True))
                        .values("count")[:1]
                    ),
                    Value(0),
                ),
                starred=Exists(
                    DatasetStar.objects.filter(
                        dataset_id=OuterRef("pk"), user=request.user
                    )
                ),
            )
        )
        if search_text:
            queryset = queryset.annotate(
                has_matching_column=Exists(
                    Column.objects.filter(
                        dataset=OuterRef("pk"),
                        deleted=False,
                        name__icontains=search_text,
                    )
                )
            )
        all_datasets = list(queryset)

    attachments = attachment_readback(request, all_datasets) if all_datasets else {}
    all_entries: list[_Entry] = []
    for dataset in all_datasets:
        attachment = attachments.get(dataset.id, {"agent_ids": [], "agents": []})
        row = _serialize_row(dataset, attachment, columns_enabled=columns_enabled)
        all_entries.append(
            _Entry(
                dataset=dataset,
                row=row,
                metadata=row["metadata"],
                tags=row["tags"],
                kind=row["kind"],
                source=dataset.source,
                owner_name=dataset.user.name if dataset.user_id else None,
                folder_path=row["folder"],
                agent_ids=attachment["agent_ids"],
                agents=attachment["agents"],
                starred=row["starred"],
                created_at=_as_utc(dataset.created_at),
                updated_at=_as_utc(dataset.updated_at),
                has_matching_column=bool(
                    getattr(dataset, "has_matching_column", False)
                ),
            )
        )

    metadata_types = _compute_metadata_types(all_entries)
    conditions = _parse_filters(params.get("filters"), metadata_types)
    group_field = _resolve_group_by(params.get("group_by"), metadata_types)

    if search_text:
        needle = search_text.lower()
        searched = [entry for entry in all_entries if _matches_search(entry, needle)]
    else:
        searched = all_entries

    matched: list[_Entry] = []
    left_out: dict[str, int] = {}
    for entry in searched:
        keep = True
        failed_non_missing = False
        missing_fields: set[str] = set()
        for field, op, target in conditions:
            ok, missing = _eval_condition(entry, field, op, target)
            if not ok:
                keep = False
                if missing:
                    missing_fields.add(field.id)
                else:
                    failed_non_missing = True
        if keep:
            matched.append(entry)
        elif not failed_non_missing:
            for field_id in missing_fields:
                left_out[field_id] = left_out.get(field_id, 0) + 1

    sort_specs = _parse_sort(params.get("sort"))
    ordered = _sort_entries(matched, sort_specs, starred_first=starred_first)

    total_count = len(ordered)
    total_pages = (total_count + page_size - 1) // page_size if total_count else 0
    start = page * page_size
    page_rows = [entry.row for entry in ordered[start : start + page_size]]

    groups = (
        _build_groups(ordered, group_field, page_size)
        if group_field is not None
        else None
    )

    return {
        "datasets": page_rows,
        "total_pages": total_pages,
        "total_count": total_count,
        "groups": groups,
        "folders": _build_folders(ordered),
        "facets": _build_facets(ordered),
        "metadata_types": metadata_types,
        "left_out": left_out,
    }
