"""Frozen table metadata for native copies, including pre-schema captures."""

from copy import deepcopy
from uuid import UUID

from model_hub.models.dataset_splits import DatasetSplit, DatasetSplitMembership
from model_hub.models.dataset_versions import DatasetVersionItem
from model_hub.models.native_experiment_runs import NativeExampleBinding


class SnapshotUnavailable(ValueError):
    pass


def capture_native_rows(dataset, rows):
    """Write-boundary only: freeze membership alongside copied row identities."""
    saved = {
        str(source): {"row_id": str(source), "order": row.order, "split_ids": []}
        for source, row in rows.items()
    }
    for source, split in (
        DatasetSplitMembership.objects.filter(
            split__dataset=dataset,
            row_id__in=rows,
        )
        .order_by("split_id")
        .values_list("row_id", "split_id")
    ):
        saved[str(source)]["split_ids"].append(str(split))
    splits = [
        {"id": str(s.pk), "name": s.name, "color": s.color}
        for s in DatasetSplit.objects.filter(dataset=dataset)
    ]
    return {"rows": saved, "splits": splits}


def capture_native_table(dataset, columns, rows):
    """Do not change native item payloads or the existing source/copy column map."""
    order = {key: index for index, key in enumerate(dataset.column_order or [])}
    columns = sorted(
        columns.items(),
        key=lambda pair: (
            order.get(str(pair[0]), len(order)),
            str(pair[0]),
        ),
    )
    config = dataset.column_config if isinstance(dataset.column_config, dict) else {}
    return {
        **capture_native_rows(dataset, rows),
        "columns": [
            {
                "id": str(source),
                "name": column.name,
                "data_type": column.data_type,
                "source": column.source,
                "metadata": column.metadata or {},
                "status": column.status,
            }
            for source, column in columns
        ],
        "column_config": {
            str(source): config.get(str(source), {}) for source, _column in columns
        },
    }


def inherit_native_table(version, items):
    """Normalize a row-snapshot parent at append time without rewriting items."""
    meta = version.metadata
    if meta.get("snapshot_format") != "dataset-rows-v1":
        return deepcopy(meta.get("table_schema", {}))
    return {
        "columns": deepcopy(meta["columns"]),
        "column_config": deepcopy(meta.get("column_config", {})),
        "splits": deepcopy(meta.get("splits", [])),
        "rows": {item.metadata["row_id"]: deepcopy(item.metadata) for item in items},
        # These items already contain a row envelope; appended items do not.
        "enveloped_example_ids": [str(item.example_id) for item in items],
    }


def adapt_native_snapshot(version, items):
    """Read only immutable JSON and bindings, never copied/live Rows or Columns.

    Old native versions saved no column labels/types/roles. Expose their captured
    IDs as untyped text columns, explicitly marked unknown, instead of inventing
    historical labels from today's schema. New captures carry the full schema.
    """
    meta = version.metadata
    column_map = meta.get("columns")
    if not isinstance(column_map, dict) or any(
        not isinstance(k, str) or not isinstance(v, str) for k, v in column_map.items()
    ):
        raise SnapshotUnavailable
    schema = meta.get("table_schema", {})
    if not isinstance(schema, dict):
        raise SnapshotUnavailable
    columns = schema.get(
        "columns",
        [
            {
                "id": key,
                "name": key,
                "data_type": "text",
                "source": "OTHERS",
                "metadata": {"snapshot_schema_unavailable": True},
            }
            for key in sorted(column_map)
        ],
    )
    saved_rows = schema.get("rows", {})
    if not isinstance(saved_rows, dict):
        raise SnapshotUnavailable
    identities = {}
    for key, row in saved_rows.items():
        try:
            example = DatasetVersionItem.example_id_for_legacy_row(UUID(key))
        except (ValueError, TypeError, AttributeError) as error:
            raise SnapshotUnavailable from error
        identities[str(example)] = row
    bindings = NativeExampleBinding.objects.filter(
        snapshot__dataset_version_id=version.pk,
    )
    if meta.get("capture") == "http-append-v1":
        bindings = NativeExampleBinding.objects.filter(
            snapshot_id=meta.get("snapshot_id"),
            snapshot__dataset_version__dataset_id=version.dataset_id,
        )
        captures = meta.get("http_rows", {})
        if not isinstance(captures, dict):
            raise SnapshotUnavailable
        for capture in captures.values():
            if not isinstance(capture, dict):
                raise SnapshotUnavailable
            key = capture.get("source_row_id")
            try:
                example = DatasetVersionItem.example_id_for_legacy_row(UUID(key))
            except (ValueError, TypeError, AttributeError) as error:
                raise SnapshotUnavailable from error
            identities.setdefault(
                str(example),
                {
                    "row_id": key,
                    "order": capture.get("row_order", 0),
                    "split_ids": [],
                },
            )
    # A reused version may have several bindings. The earliest is authoritative.
    for binding in bindings.order_by("created_at", "id").values(
        "source_row_id",
        "row_order",
        "version_item__example_id",
    ):
        identities.setdefault(
            str(binding["version_item__example_id"]),
            {
                "row_id": str(binding["source_row_id"]),
                "order": binding["row_order"],
                "split_ids": [],
            },
        )
    enveloped = schema.get("enveloped_example_ids", [])
    if not isinstance(enveloped, list) or any(
        not isinstance(v, str) for v in enveloped
    ):
        raise SnapshotUnavailable
    enveloped = set(enveloped)
    adapted = []
    for index, item in enumerate(items):
        if str(item["example_id"]) in enveloped:
            adapted.append(item)
            continue
        row = identities.get(str(item["example_id"]))
        if row is None and item["legacy_row_id"] is not None:
            row = {"row_id": str(item["legacy_row_id"]), "order": index}
        if not isinstance(row, dict) or not isinstance(item["metadata"], dict):
            raise SnapshotUnavailable
        adapted.append({**item, "metadata": {**row, "metadata": item["metadata"]}})
    return {
        "snapshot_format": "dataset-rows-v1",
        "columns": columns,
        "splits": schema.get("splits", []),
        "column_config": schema.get("column_config", {}),
    }, adapted
