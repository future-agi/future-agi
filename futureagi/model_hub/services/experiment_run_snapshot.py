"""The dataset version of an uploaded run that names no version of its own.

A run needs an immutable version of the rows it ran on. A caller that only knows
the dataset gets one here: the latest version while it still holds exactly the
dataset's live rows, else a new capture of all of them.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from uuid import UUID

from django.core.exceptions import ValidationError

from accounts.models.user import User
from model_hub.models.dataset_versions import DatasetVersion, DatasetVersionItem
from model_hub.models.develop_dataset import Cell, Dataset, Row
from model_hub.models.experiments import ExperimentRun
from model_hub.services.dataset_schema import user_columns
from model_hub.services.dataset_version_save import (
    _max_snapshot_bytes,
    snapshot_size_warning,
)
from model_hub.services.dataset_version_service import (
    DatasetVersionItemInput,
    create_dataset_version,
)
from model_hub.services.experiment_run_writes import RunWriteError

# The format of the runner scripts' own snapshots: each row's input is its values
# by column name. The "capture" key keeps it out of the versions people saved.
CAPTURE = "external-runner-v1"
_DESCRIPTION = "Rows captured for an uploaded run"


@dataclass(frozen=True)
class _LiveRow:
    metadata: dict
    values: dict[UUID, str | None]


def _column_labels(dataset: Dataset) -> dict[UUID, str]:
    """{column id: name} in table order; a repeated name also carries its id."""
    order = {key: index for index, key in enumerate(dataset.column_order or [])}
    labels: dict[UUID, str] = {}
    for column in sorted(
        user_columns(dataset),
        key=lambda c: (order.get(str(c.id), len(order)), c.created_at, str(c.id)),
    ):
        taken = column.name in labels.values()
        labels[column.id] = f"{column.name} ({column.id})" if taken else column.name
    return labels


def _live_rows(dataset: Dataset, column_ids) -> dict[UUID, _LiveRow]:
    rows = {
        row_id: _LiveRow(metadata or {}, {})
        for row_id, metadata in Row.no_workspace_objects.filter(
            dataset=dataset, deleted=False
        )
        .order_by("order", "id")
        .values_list("id", "metadata")
    }
    refusal = snapshot_size_warning(row_count=len(rows))["warning"]
    if refusal:
        raise RunWriteError(refusal)
    size, limit = 0, _max_snapshot_bytes()
    for row_id, column_id, value in (
        Cell.no_workspace_objects.filter(
            dataset=dataset,
            row__deleted=False,
            column_id__in=list(column_ids),
            deleted=False,
        )
        .values_list("row_id", "column_id", "value")
        .iterator(chunk_size=5000)
    ):
        if row_id not in rows:
            continue
        size += len((value or "").encode("utf-8"))
        if size > limit:
            raise RunWriteError(snapshot_size_warning(byte_size=size)["warning"])
        rows[row_id].values[column_id] = value
    return rows


def _text(value) -> str | None:
    if value is None or isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False)


def _holds(item: Mapping, row: _LiveRow, labels: dict[UUID, str]) -> bool:
    """Whether a version's item is this live row, in any format a version stores."""
    stored, metadata = item["input"], item["metadata"] or {}
    if not isinstance(stored, dict):
        return False
    if set(stored) == {"values"} and isinstance(stored["values"], dict):
        # Saved from the grid or captured by an experiment: values by column id.
        saved = {key: stored["values"].get(str(key)) for key in labels}
        kept = metadata.get("metadata") or {} if "row_id" in metadata else metadata
        if kept != row.metadata:
            return False
    else:
        if not set(stored) <= set(labels.values()):
            return False
        saved = {key: stored.get(label) for key, label in labels.items()}
    return all(_text(value) == row.values.get(key) for key, value in saved.items())


def _example_ids(row_id: UUID, carried: dict[UUID, UUID]) -> set[UUID]:
    """Every id a caller can name this live row by."""
    return {
        row_id,
        DatasetVersionItem.example_id_for_legacy_row(row_id),
        carried.get(row_id, row_id),
    }


def dataset_version_for_run(
    *,
    dataset: Dataset,
    created_by: User,
    run_id: UUID,
    example_ids: Collection[UUID],
) -> DatasetVersion:
    """The version to pin; call it in the transaction that creates the run.

    The dataset row is locked first (the order every version and run writer uses),
    so two uploads of one dataset never capture it twice.
    """
    Dataset.no_workspace_objects.select_for_update().filter(pk=dataset.pk).only(
        "id"
    ).first()
    # A retry of the same run keeps the version its first request got, even when
    # rows changed since.
    replayed = (
        ExperimentRun.all_objects.select_related("dataset_version")
        .filter(pk=run_id, dataset_version__dataset_id=dataset.pk)
        .first()
    )
    if replayed is not None:
        return replayed.dataset_version

    labels = _column_labels(dataset)
    rows = _live_rows(dataset, labels)
    latest = (
        DatasetVersion.no_workspace_objects.filter(dataset=dataset, deleted=False)
        .order_by("-created_at", "-id")
        .first()
    )
    items = (
        list(
            DatasetVersionItem.no_workspace_objects.filter(
                dataset_version=latest, deleted=False
            ).values("example_id", "legacy_row_id", "input", "metadata")
        )
        if latest is not None
        else []
    )
    by_row = {item["legacy_row_id"]: item for item in items if item["legacy_row_id"]}
    requested = set(example_ids)
    if (
        latest is not None
        and rows
        and len(items) == len(by_row)
        and by_row.keys() == rows.keys()
        and all(_holds(by_row[row_id], row, labels) for row_id, row in rows.items())
    ):
        return latest

    carried = {row_id: item["example_id"] for row_id, item in by_row.items()}
    live = set().union(*(_example_ids(row_id, carried) for row_id in rows))
    if not requested <= live:
        in_latest = {item["example_id"] for item in items} | set(by_row)
        if latest is not None and requested <= in_latest:
            # Rows kept only in a version (uploaded there, or deleted since).
            return latest
        raise RunWriteError("run plan contains an example outside the dataset's rows")
    return _capture(dataset, created_by, latest, labels, rows, carried)


def _capture(dataset, created_by, latest, labels, rows, carried) -> DatasetVersion:
    try:
        return create_dataset_version(
            dataset=dataset,
            items=[
                DatasetVersionItemInput(
                    # A row keeps the example id its earlier versions gave it.
                    example_id=carried.get(row_id),
                    legacy_row_id=row_id,
                    input={
                        label: row.values.get(column_id)
                        for column_id, label in labels.items()
                    },
                    metadata=row.metadata,
                )
                for row_id, row in rows.items()
            ],
            created_by=created_by,
            parent_version=latest,
            description=_DESCRIPTION,
            metadata={"capture": CAPTURE, "column_order": list(labels.values())},
        )
    except ValidationError as exc:
        raise RunWriteError(
            f"the dataset's rows could not be captured: {'; '.join(exc.messages)}"
        ) from exc
