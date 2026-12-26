"""Render immutable row snapshots without reading mutable rows or cells."""

import json
import os
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from django.conf import settings
from rest_framework.exceptions import APIException, ValidationError

from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.services.dataset_failed_filters import (
    COLLAB_FILTERS,
    FAILED_FILTERS,
    _nested_matches,
    _nested_values,
    nested_filter_path,
)
from model_hub.services.dataset_table_format import (
    format_table_column,
    format_table_row,
)
from model_hub.services.dataset_version_native import (
    SnapshotUnavailable,
    adapt_native_snapshot,
)

# Filters of the live grid that read what a version does not hold: results (an
# expression can name one), comments, assignments and detected languages.
LATEST_ONLY_FILTERS = (
    FAILED_FILTERS
    | COLLAB_FILTERS
    | {"system:cell_error", "system:expression", "system:language"}
)

VERSIONING_SWITCH = "DSX_DATASET_VERSIONING_ENABLED"
_OFF_VALUES = {"false", "0", "no", "off"}


def versioning_enabled():
    """Versioning is on unless the deployment explicitly turns it off.

    Read per request, so an operator's change applies without a code deploy.
    A boolean settings override, when present, decides; otherwise an unset or
    blank variable keeps it on and ``false``, ``0``, ``no`` or ``off`` turn it
    off.
    """
    override = getattr(settings, VERSIONING_SWITCH, None)
    if isinstance(override, bool):
        return override
    value = os.environ.get(VERSIONING_SWITCH, "").strip().lower()
    return value not in _OFF_VALUES


class VersioningOff(APIException):
    status_code = 409
    default_detail = "Dataset versioning is switched off."
    default_code = "dataset_versioning_off"


class VersioningSwitchMixin:
    """Refuse every method of a version route while versioning is off.

    Runs in initial(), before authentication, parsing or any write, so
    version-route saves create no version.
    """

    def initial(self, request, *args, **kwargs):
        if not versioning_enabled():
            raise VersioningOff()
        return super().initial(request, *args, **kwargs)


def require_dataset_versioning(view_cls):
    """Class decorator that refuses every HTTP method while versioning is off.

    Wraps ``initial()`` on ``view_cls`` without altering its ``(APIView)`` base
    class declaration so contract scanners and view wrappers remain intact.
    """
    # Resolve the inherited initial() per call, not at import time, so a
    # later patch or override of APIView.initial is still honoured.
    own_initial = view_cls.__dict__.get("initial")

    def initial(self, request, *args, **kwargs):
        if not versioning_enabled():
            raise VersioningOff()
        if own_initial is not None:
            return own_initial(self, request, *args, **kwargs)
        return super(view_cls, self).initial(request, *args, **kwargs)

    view_cls.initial = initial
    return view_cls


def _snapshot(version):
    if version is None:
        return {}, [], [], {}
    meta = version.metadata
    items = list(
        DatasetVersionItem.no_workspace_objects.filter(
            dataset_version=version,
            deleted=False,
        )
        .order_by("created_at", "id")
        .values(
            "id",
            "example_id",
            "input",
            "metadata",
            "legacy_row_id",
        )
    )
    if not meta and not items:
        # A baseline created before snapshots existed holds no rows to read.
        return {}, [], [], {}
    if isinstance(meta, dict) and meta.get("capture") in {
        "native-snapshot-v1",
        "http-append-v1",
    }:
        meta, items = adapt_native_snapshot(version, items)
    if not isinstance(meta, dict) or (
        meta.get("snapshot_format") != "dataset-rows-v1"
        or not isinstance(meta.get("columns"), list)
        or not isinstance(meta.get("splits"), list)
        or not isinstance(meta.get("column_config", {}), dict)
    ):
        raise SnapshotUnavailable
    if any(
        not isinstance(c, dict)
        or not all(
            isinstance(c.get(key), str) for key in ("id", "name", "data_type", "source")
        )
        for c in meta["columns"]
    ):
        raise SnapshotUnavailable
    rows = {}
    for item in items:
        data, saved = item["input"], item["metadata"]
        if (
            not isinstance(data, dict)
            or not isinstance(saved, dict)
            or (
                not isinstance(data.get("values"), dict)
                or not isinstance(saved.get("row_id"), str)
                or not isinstance(saved.get("order", 0), int)
                or not isinstance(saved.get("split_ids", []), list)
                or any(not isinstance(v, str) for v in saved.get("split_ids", []))
                or not isinstance(saved.get("metadata") or {}, dict)
            )
        ):
            raise SnapshotUnavailable
        rows[str(item["example_id"])] = {
            "values": data["values"],
            "saved": saved,
            "version_item_id": str(item["id"]),
        }
    return rows, meta["columns"], meta["splits"], meta.get("column_config", {})


class ComparisonUnavailable(SnapshotUnavailable):
    pass


def _comparison_snapshot(version):
    try:
        return _snapshot(version)
    except SnapshotUnavailable as error:
        raise ComparisonUnavailable from error


def _text(value):
    return (
        value
        if isinstance(value, str)
        else json.dumps(value, sort_keys=True, ensure_ascii=False)
    ).casefold()


def _matches(value, config, *, membership=False):
    op, wanted = config["filter_op"], config.get("filter_value")
    empty = value is None or value in ("", "[]", [])
    if op in {"is_null", "is_not_null"}:
        return empty if op == "is_null" else not empty
    terms = wanted if isinstance(wanted, list) else [wanted]
    if membership:
        hit = any(not value if v == "__none__" else v in (value or []) for v in terms)
        return not hit if op in {"not_in", "not_equals"} else hit
    if op in {"contains", "not_contains", "starts_with", "ends_with"}:
        if wanted is None:
            return True
        text = _text(value) if value is not None else ""
        hit = any(
            (
                _text(t) in text
                if op in {"contains", "not_contains"}
                else text.startswith(_text(t))
                if op == "starts_with"
                else text.endswith(_text(t))
            )
            for t in terms
        )
        return not hit if op == "not_contains" else hit

    def comparable(raw):
        if config["filter_type"] == "number":
            return Decimal(str(raw))
        if config["filter_type"] == "datetime":
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return parsed.replace(tzinfo=UTC) if not parsed.tzinfo else parsed
        return _text(raw)

    try:
        actual, bounds = comparable(value), [comparable(v) for v in terms]
        if op in {"equals", "not_equals", "in", "not_in"}:
            hit = (
                any(comparable(v) in bounds for v in value)
                if isinstance(value, list)
                else actual in bounds
            )
            return not hit if op in {"not_equals", "not_in"} else hit
        if op in {"between", "not_between"}:
            hit = len(bounds) == 2 and bounds[0] <= actual <= bounds[1]
            return not hit if op == "not_between" else hit
        return {
            "greater_than": actual > bounds[0],
            "less_than": actual < bounds[0],
            "greater_than_or_equal": actual >= bounds[0],
            "less_than_or_equal": actual <= bounds[0],
        }[op]
    except (InvalidOperation, TypeError, ValueError, IndexError):
        return False


def _select(rows, columns, query):
    column_map = {str(c["id"]): c for c in columns}
    system = {
        "system:splits",
        "system:status",
        "system:source",
        "system:source_type",
        "system:source_project",
        "system:source_kind",
        "system:row_ids",
        "system:tags",
        "system:order",
        "order",
    }
    ops = {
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
        "greater_than",
        "less_than",
        "greater_than_or_equal",
        "less_than_or_equal",
        "between",
        "not_between",
    }
    frozen_columns = {
        key: SimpleNamespace(data_type=column["data_type"])
        for key, column in column_map.items()
    }
    nested = {
        rule["column_id"]: parsed
        for rule in query["filters"]
        if (parsed := nested_filter_path(rule, frozen_columns)) is not None
    }
    for rule in query["filters"] + query["sort"]:
        allowed = column_map.keys() | system
        if "filter_config" in rule:
            allowed |= nested.keys()
        if rule["column_id"] in LATEST_ONLY_FILTERS and "filter_config" in rule:
            raise ValidationError(
                "This filter works on the latest rows only. Clear it, or go back "
                "to the latest version."
            )
        if rule["column_id"] not in allowed:
            raise ValidationError({"filters": "Unknown snapshot column."})
        config = rule.get("filter_config")
        if config and (
            config["filter_op"] not in ops
            or (
                rule["column_id"] == "system:splits"
                and config["filter_op"]
                not in {
                    "in",
                    "not_in",
                    "equals",
                    "not_equals",
                    "is_null",
                    "is_not_null",
                }
            )
        ):
            raise ValidationError({"filters": "Unsupported snapshot filter."})

    def value(row, column_id):
        saved = row["saved"]
        if column_id == "system:splits":
            return saved.get("split_ids", [])
        if column_id in {"order", "system:order"}:
            return saved.get("order", 0)
        if column_id == "system:row_ids":
            return saved["row_id"]
        meta = saved.get("metadata") or {}
        if column_id == "system:status":
            return meta.get("status", "approved")
        if column_id.startswith("system:source"):
            source = meta.get("source") or {}
            if not isinstance(source, dict):
                return source
            if column_id == "system:source_kind":
                kind = source.get("kind")
                kind = source.get("type") if kind is None else kind
                return "file" if kind == "upload" else kind
            key = "project_id" if column_id == "system:source_project" else "type"
            return source.get(key)
        if column_id == "system:tags":
            return meta.get("tags", [])
        return row["values"].get(column_id)

    def matches(row, rule):
        cid, config = rule["column_id"], rule["filter_config"]
        if cid in nested:
            base, tokens = nested[cid]
            raw = row["values"].get(base)
            raw = raw if isinstance(raw, str) else json.dumps(raw)
            hit = _nested_matches(_nested_values(raw, tokens), config)
            return not hit if config["filter_op"] == "is_null" else hit
        return _matches(value(row, cid), config, membership=cid == "system:splits")

    ids = set(query["row_ids"])
    key = query["search"].get("key", "").casefold()
    types = query["search"].get("type", [])
    archived = any(
        rule["column_id"] == "system:status"
        and "archived" in str(rule["filter_config"].get("filter_value", ""))
        for rule in query["filters"]
    )
    selected = [
        row
        for row in rows
        if (
            (archived or value(row, "system:status") != "archived")
            and (not ids or row["saved"]["row_id"] in ids)
            and all(matches(row, rule) for rule in query["filters"])
            and (
                not key
                or any(
                    key in _text(v)
                    for cid, v in row["values"].items()
                    if v is not None
                    and cid in column_map
                    and (not types or column_map[cid]["data_type"] in types)
                )
            )
        )
    ]
    selected.sort(key=lambda r: (r["saved"].get("order", 0), r["saved"]["row_id"]))
    for rule in reversed(query["sort"]):
        cid = rule["column_id"]
        if column_map.get(cid, {}).get("data_type") == "datetime":
            # Live sorting excludes absent cells, and orders SQL NULL last in
            # both directions. Invalid saved text also stays last, never crashes
            # an immutable read. Naive stored timestamps are interpreted as UTC.
            dated, empty = [], []
            for row in selected:
                if cid not in row["values"]:
                    continue
                try:
                    instant = datetime.fromisoformat(
                        str(value(row, cid)).replace("Z", "+00:00")
                    )
                    if instant.tzinfo is None:
                        instant = instant.replace(tzinfo=UTC)
                    dated.append((instant.astimezone(UTC), row))
                except (ValueError, TypeError, OverflowError):
                    empty.append(row)
            dated.sort(key=lambda pair: pair[0], reverse=rule["type"] == "descending")
            selected = [row for _instant, row in dated] + empty
            continue

        def sort_key(row, cid=cid):
            val = value(row, cid)
            if cid in {"order", "system:order"} or column_map.get(cid, {}).get(
                "data_type"
            ) in {"integer", "float"}:
                try:
                    number = Decimal(str(val))
                    return (0, number) if number.is_finite() else (1, Decimal(0))
                except InvalidOperation:
                    return (1, Decimal(0))
            return val is None, _text(val)

        valid, empty = [], []
        for row in selected:
            missing, key = sort_key(row)
            if missing:
                empty.append(row)
            else:
                valid.append((key, row))
        valid.sort(key=lambda pair: pair[0], reverse=rule["type"] == "descending")
        selected = [row for _key, row in valid] + empty
    return selected


def build_version_table(version, query):
    versions = list(
        DatasetVersion.all_objects.filter(dataset_id=version.dataset_id).order_by(
            "created_at", "id"
        )
    )
    numbers = {v.id: n for n, v in enumerate(versions, 1)}
    latest = next((v for v in reversed(versions) if not v.deleted), version)
    comparing = query["compare"] != "none"
    comparing_in = query["compare"] == "in"
    # "In" compares adjacent version numbers, not optional import lineage.
    previous = numbers[version.id] - 2
    other = versions[previous] if previous >= 0 else None
    if not comparing_in:
        other = latest if comparing else None
    current, columns, splits, display = _snapshot(version)
    against, other_columns, other_splits, other_display = _comparison_snapshot(other)
    number, against_number = numbers[version.id], numbers.get(other.id) if other else 0
    change = query.get("change")
    latest_view = not comparing_in and change == "added"
    use_other = latest_view or (comparing_in and change == "deleted")
    records = against if use_other else current
    if use_other:
        columns, splits, display = other_columns, other_splits, other_display
    restored = {}
    if comparing_in and change == "deleted" and latest.id != version.id:
        latest_rows = _comparison_snapshot(latest)[0]
        restored_ids = (against.keys() - current.keys()) & latest_rows.keys()
        later = [v.id for v in versions if numbers[v.id] > number]
        for example_id, version_id in DatasetVersionItem.no_workspace_objects.filter(
            dataset_version_id__in=later,
            example_id__in=restored_ids,
            deleted=False,
        ).values_list("example_id", "dataset_version_id"):
            key = str(example_id)
            restored[key] = min(
                restored.get(key, numbers[latest.id]), numbers[version_id]
            )
    marked = []
    for example_id, record in records.items():
        if not comparing:
            marked.append({**record, "change": None})
            continue
        peer = current.get(example_id) if use_other else against.get(example_id)
        mark = None
        if use_other:
            if peer is not None:
                continue
            mark = {
                "kind": "added" if latest_view else "deleted",
                "version": against_number if latest_view else number,
            }
            if example_id in restored:
                mark.update(in_latest=True, restored_in=restored[example_id])
        elif peer is None:
            mark = (
                {"kind": "added", "version": number}
                if comparing_in
                else {"kind": "deleted_later", "against": against_number}
            )
        else:
            a, b = record["values"], peer["values"]
            changed = sorted(
                cid
                for cid in a.keys() | b.keys()
                if (cid in a) != (cid in b)
                or json.dumps(a.get(cid), sort_keys=True)
                != json.dumps(b.get(cid), sort_keys=True)
            )
            if changed or set(record["saved"].get("split_ids", [])) != set(
                peer["saved"].get("split_ids", [])
            ):
                mark = {
                    "kind": "modified",
                    "against": against_number,
                    "changed_column_ids": changed,
                    "previous_values" if comparing_in else "latest_values": {
                        cid: b[cid] for cid in changed if cid in b
                    },
                }
        wanted = "deleted_later" if not comparing_in and change == "deleted" else change
        if change and (mark is None or mark["kind"] != wanted):
            continue
        marked.append({**record, "change": mark})
    selected = _select(marked, columns, query)
    size, page = query["page_size"], query["current_page_index"]
    column_objects = [
        SimpleNamespace(
            **{
                **c,
                "source_id": c.get("source_id"),
                "metadata": c.get("metadata", {}),
                "status": c.get("status", "Completed"),
            }
        )
        for c in columns
    ]
    column_config = [
        format_table_column(c, display, i, status=c.status)
        for i, c in enumerate(column_objects)
    ]
    table = []
    for record in selected[page * size : (page + 1) * size]:
        saved = record["saved"]
        cells = [
            SimpleNamespace(
                id=None,
                column_id=c.id,
                column=c,
                value=record["values"][str(c.id)],
                status="pass",
                value_infos=[],
                feedback_info={},
            )
            for c in column_objects
            if str(c.id) in record["values"]
        ]
        row = format_table_row(
            SimpleNamespace(id=saved["row_id"], order=saved.get("order", 0)),
            cells,
            annotation_status=lambda *_: None,
        )
        row["version_item_id"] = record["version_item_id"]
        metadata = saved.get("metadata") or {}
        row["row_meta"] = {
            **{
                key: metadata[key]
                for key in (
                    "status",
                    "status_reason",
                    "kind",
                    "expected_source",
                    "production",
                    "content",
                    "tags",
                    "validation",
                    "added_in_version",
                    "last_changed_in_version",
                )
                if key in metadata
            },
            "source": metadata.get("source"),
            "split_ids": saved.get("split_ids", []),
            "metadata": saved.get("metadata", {}),
            "created_at": saved.get("created_at"),
            "updated_at": saved.get("updated_at"),
            "change": record["change"],
        }
        table.append(row)
    more = (page + 1) * size < len(selected)
    return {
        "table": table,
        "column_config": column_config,
        "metadata": {
            "dataset_name": version.dataset.name,
            "total_rows": len(selected),
            "total_pages": (len(selected) + size - 1) // size,
            "page_size": size,
            "current_page_index": page,
            "has_more": more,
            "next_page_index": page + 1 if more else None,
            "next_cursor": None,
            "is_exact": True,
            "snapshot_bound": False,
            "error_messages": [],
            "status": {"dataset_status": "Completed"},
            "splits": splits,
            "as_of": {
                "number": number,
                "latest_number": numbers[latest.id],
                "compare": query["compare"],
                "change": change,
                "latest_view": latest_view,
            },
        },
        "dataset_config": {},
        "synthetic_dataset": False,
        "is_processing_data": False,
    }
