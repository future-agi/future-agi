"""Net changes from immutable inputs, expected outputs and saved row state."""

import json

from model_hub.services.bounded_dataset_read import (
    BoundedDatasetReadDeadline,
    bounded_dataset_read,
)
from model_hub.services.dataset_version_snapshot import SnapshotReader


def snapshot_rows(version, reader=None):
    reader = reader or SnapshotReader(BoundedDatasetReadDeadline.start())
    return reader.read(version)[0]


def row_identity(row):
    order = row["order"]
    label = str(order + 1) if type(order) is int else row["row_id"]
    return {"row_id": row["row_id"], "order": order, "row_label": f"Row {label}"}


def row_order(row):
    return (row["order"] is None, row["order"], row["row_id"])


def _encoded(value):
    return json.dumps(value, sort_keys=True)


def changed_cells(old, new, names):
    """Compare separate namespaces before assigning collision-free display keys."""
    before, after = old["values"], new["values"]
    keys = before.keys() | after.keys()
    cells = {
        key: {
            "column_name": names.get(key, key),
            "before": before.get(key),
            "after": after.get(key),
        }
        for key in sorted(keys)
        if key not in before
        or key not in after
        or _encoded(before[key]) != _encoded(after[key])
    }
    if _encoded(old["expected"]) != _encoded(new["expected"]):
        key = "expected"
        while key in keys:
            key = "expected:" + key
        cells[key] = {
            "column_name": "Expected",
            "before": old["expected"],
            "after": new["expected"],
        }
    return cells


@bounded_dataset_read()
def version_diff(versions, start, end, row_id=None, *, reader=None):
    reader = reader or SnapshotReader(BoundedDatasetReadDeadline.start())
    deadline = reader.deadline
    after = versions[end]
    left, old_columns = reader.read(versions[start] if start >= 0 else None)
    right, columns = reader.read(after)
    names = {str(c["id"]): c["name"] for c in old_columns + columns}
    rows, statuses = {}, []
    counts = {
        "added": 0,
        "modified": 0,
        "deleted": 0,
        "split_changes": 0,
        "status_changes": 0,
    }
    for key in left.keys() | right.keys():
        deadline.checkpoint()
        old, new = left.get(key), right.get(key)
        row = new or old
        cells = changed_cells(old, new, names) if old and new else {}
        splits = {
            "before": (old or {}).get("splits", []),
            "after": (new or {}).get("splits", []),
        }
        split_change = old and new and splits["before"] != splits["after"]
        counts["split_changes"] += bool(split_change)
        kind = (
            "added"
            if old is None
            else "deleted"
            if new is None
            else "modified"
            if cells
            else "splits"
            if split_change
            else None
        )
        if kind in {"added", "modified", "deleted"}:
            counts[kind] += 1
        identity = row_identity(row)
        if row_id and row["row_id"] != str(row_id):
            continue
        if old and new and old["status"] != new["status"]:
            statuses.append(
                {**identity, "before": old["status"], "after": new["status"]}
            )
        if kind:
            preview = (
                next(
                    (
                        {
                            "column_id": col,
                            "column_name": names.get(col, col),
                            "value": val,
                        }
                        for col, val in row["values"].items()
                        if isinstance(val, str) and val
                    ),
                    None,
                )
                if kind in {"added", "deleted"}
                else None
            )
            rows[key] = {
                **identity,
                "kind": kind,
                "version": end + 1,
                "cells": cells,
                "splits": splits,
                "preview": preview,
            }
    previous = left
    for index in range(start + 1, end + 1) if rows else ():
        deadline.checkpoint()
        current = right if index == end else snapshot_rows(versions[index], reader)
        for key, row in rows.items():
            deadline.checkpoint()
            old, new = previous.get(key), current.get(key)
            kind = row["kind"]
            fields = (
                ("splits",)
                if kind == "splits"
                else (
                    "values",
                    "expected",
                    "splits",
                    "status",
                    "metadata",
                )
            )
            changed = (
                (old is None and new is not None)
                if kind == "added"
                else (
                    (old is not None and new is None)
                    if kind == "deleted"
                    else old
                    and new
                    and any(
                        _encoded(old[field]) != _encoded(new[field]) for field in fields
                    )
                )
            )
            if changed:
                row["version"] = index + 1
        previous = current
    counts["status_changes"] = len(statuses)
    deadline.before_query()
    split_defs = (
        type(after)
        .all_objects.filter(pk=after.pk)
        .values_list(
            "metadata__splits",
            flat=True,
        )
        .get()
        or []
    )
    deadline.checkpoint()
    return {
        "from": start + 1,
        "to": end + 1,
        "counts": counts,
        "rows": sorted(rows.values(), key=row_order),
        "status_rows": sorted(statuses, key=row_order),
        "split_defs": split_defs,
        "emptied_by_type_change": [],
        "has_more": False,
    }


@bounded_dataset_read()
def historical_row_selection(versions, index, query, *, deadline=None):
    """Shared table/row selection; navigation never scans history for attribution."""
    from django.db.models import F, Window
    from django.db.models.functions import RowNumber
    from rest_framework.exceptions import ValidationError

    from model_hub.models.dataset_versions import DatasetVersionItem
    from model_hub.services.dataset_version_filters import (
        filter_snapshot_rows,
        scalar_value,
    )

    deadline = deadline or BoundedDatasetReadDeadline.start()
    reader = SnapshotReader(deadline)
    latest = max(i for i, version in enumerate(versions) if not version.deleted)
    since = query.get("compare", "since") == "since"
    start, end = (index, latest) if since else (index - 1, index)
    left, _ = reader.read(versions[start] if start >= 0 else None)
    right, _ = reader.read(versions[end])
    wanted = query.get("change")
    source = (
        end
        if since and wanted == "added"
        else (start if not since and wanted == "deleted" else index)
    )
    if source < 0:
        return []
    records, columns = reader.read(versions[source])
    names = {str(c["id"]): c["name"] for c in columns}
    selected, markers = [], {}
    for key, row in records.items():
        deadline.checkpoint()
        old, new = left.get(key), right.get(key)
        cells = changed_cells(old, new, names) if old and new else {}
        kind = (
            "added"
            if old is None
            else "deleted"
            if new is None
            else "modified"
            if cells
            else None
        )
        if wanted and kind != wanted:
            continue
        marker = None
        if kind == "modified":
            side = "after" if since else "before"
            marker = {
                "kind": kind,
                "against": end + 1 if since else start + 1,
                "changed_column_ids": list(cells),
                "latest_values" if since else "previous_values": {
                    column: cell[side] for column, cell in cells.items()
                },
            }
        elif kind:
            marker = {"kind": kind, "version": end + 1}
            if since and kind == "deleted":
                marker = {"kind": "deleted_later", "against": end + 1}
        markers[row["row_id"]] = marker
        selected.append(row)
    selected = filter_snapshot_rows(
        selected, query.get("filters", []), columns, deadline
    )
    search = str(query.get("search", {}).get("key", "")).casefold()
    if search:
        matching = []
        for row in selected:
            deadline.checkpoint()
            if any(search in str(v).casefold() for v in row["values"].values()):
                matching.append(row)
        selected = matching
    selected.sort(key=row_order)
    for sort in query.get("sort", []):
        deadline.checkpoint()
        column_id = sort["column_id"]
        if column_id != "system:order" and column_id not in names:
            raise ValidationError({"sort": "Unknown snapshot column."})

        def value(row, column_id=column_id):
            deadline.checkpoint()
            return (
                row["order"]
                if column_id == "system:order"
                else (row["values"].get(column_id))
            )

        def sort_value(row, value=value):
            raw = value(row)
            number = scalar_value(raw, "number")
            return (0, number) if number is not None else (1, str(raw).casefold())

        selected.sort(key=row_order)
        present = [r for r in selected if value(r) is not None]
        missing = [r for r in selected if value(r) is None]
        selected = (
            sorted(present, key=sort_value, reverse=sort["type"] == "descending")
            + missing
        )
    if not since and wanted == "deleted" and selected and latest > index:
        current, _ = reader.read(versions[latest])
        ids = {r["row_id"] for r in selected}
        restored = {key: row for key, row in current.items() if row["row_id"] in ids}
        if restored:
            deadline.before_query()
            first = (
                DatasetVersionItem.objects.filter(
                    dataset_version_id__in=[v.id for v in versions[index + 1 :]],
                    example_id__in=restored,
                    deleted=False,
                )
                .annotate(
                    _first=Window(
                        expression=RowNumber(),
                        partition_by=[F("example_id")],
                        order_by=[
                            F("dataset_version__created_at").asc(),
                            F("dataset_version_id").asc(),
                        ],
                    )
                )
                .filter(_first=1)
                .order_by()
                .values_list(
                    "example_id",
                    "dataset_version_id",
                )
            )
            numbers = {v.id: i + 1 for i, v in enumerate(versions)}
            for key, version_id in first:
                deadline.checkpoint()
                markers[restored[key]["row_id"]].update(
                    in_latest=True,
                    restored_in=numbers[version_id],
                )
    result = []
    for row in selected:
        deadline.checkpoint()
        result.append(
            {
                "row_id": row["row_id"],
                "order": row["order"],
                **{
                    key: {"cell_value": value, "cell_id": None, "status": "pass"}
                    for key, value in row["values"].items()
                },
                "row_meta": {
                    **row["metadata"],
                    "split_ids": row["splits"],
                    "status": row["status"],
                    "change": markers[row["row_id"]],
                },
            }
        )
    deadline.checkpoint()
    return result
